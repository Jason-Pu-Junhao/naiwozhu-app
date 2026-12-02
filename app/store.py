# -*- coding: utf-8 -*-
"""SQLite 中的本地业务数据。交我办导入和双端同步仍使用 JSON。

整份快照存为一个值，手动条目和隐藏记录按 ID 独立存储。
写入只保存事实字段，读出时用 decorate 计算剩余时间等派生字段。
"""
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from model import (CST, KIND_DEADLINE, KIND_SCHEDULE, KINDS, SRC_MANUAL,
                   parse_dt, make_deadline, make_schedule, sort_items,
                   strip_derived, decorate, rec_key)
import calendar_import

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DATA_DIR = os.path.join(HERE, "data")

# 想换个地方存数据（比如放进 U 盘、或者测试用临时目录），设这个环境变量。
# 测试靠它避免碰到你真实的日历和手动记录。
ENV_DATA_DIR = "NAIWOZHU_DATA_DIR"

MANUAL_RETENTION = timedelta(days=10)

_LEGACY_VALUES = ("calendar", "canvas", "demo", "device", "sync")
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, payload TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS manual (
        id TEXT PRIMARY KEY, payload TEXT NOT NULL,
        deleted INTEGER NOT NULL, expires_at REAL
    )""",
    "CREATE INDEX IF NOT EXISTS manual_expiry ON manual(expires_at) WHERE deleted = 1",
    """CREATE TABLE IF NOT EXISTS hides (
        id TEXT PRIMARY KEY, payload TEXT NOT NULL, deleted INTEGER NOT NULL
    )""",
    "CREATE TABLE IF NOT EXISTS purged_manual (id TEXT PRIMARY KEY)",
)


def _now_iso():
    return datetime.now(timezone.utc).astimezone(CST).isoformat()


class ItemError(ValueError):
    """改/删条目时给用户看的错误。status 是建议的 HTTP 状态码。"""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _as_iso(value):
    """接受 datetime 或字符串，统一成 ISO 文本；None 原样返回。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


class Store:
    def __init__(self, data_dir=None):
        # 数据目录三级覆盖：显式传参 > 环境变量 > 默认 app/data/
        self.dir = (data_dir or os.environ.get(ENV_DATA_DIR)
                    or DEFAULT_DATA_DIR)
        self.inbox = os.path.join(self.dir, "inbox")
        self.db_path = os.path.join(self.dir, "store.sqlite3")
        os.makedirs(self.inbox, exist_ok=True)
        self._local = threading.local()
        with self.transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in _SCHEMA:
                    db.execute(statement)
                self._import_legacy()
                db.execute("PRAGMA user_version = 1")
            elif version != 1:
                raise ValueError(f"数据库版本不受支持：{version}")
            self.device_id()

    @contextmanager
    def transaction(self, *, write=True):
        """同一线程的嵌套 Store 操作共用事务。跨进程写入由 SQLite 串行化。"""
        db = getattr(self._local, "db", None)
        if db is not None:
            yield db
            return
        db = sqlite3.connect(self.db_path, timeout=10)
        try:
            db.execute("PRAGMA secure_delete = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            self._local.db = db
            with db:
                yield db
        finally:
            self._local.db = None
            db.close()

    def _get(self, name):
        with self.transaction(write=False) as db:
            row = db.execute("SELECT payload FROM state WHERE name = ?", (name,)).fetchone()
            return json.loads(row[0]) if row else None

    def _set(self, name, value):
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)",
                       (name, json.dumps(value, ensure_ascii=False)))

    def _import_legacy(self):
        """首次打开时一次性导入。损坏文件会使整个迁移回滚。"""
        def read(name):
            path = os.path.join(self.dir, name + ".json")
            try:
                with open(path, encoding="utf-8") as source:
                    value = json.load(source)
            except FileNotFoundError:
                return None
            except (OSError, ValueError) as exc:
                raise ValueError(f"无法迁移 {path}：{exc}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"无法迁移 {path}：需要 JSON 对象")
            return value

        for name in _LEGACY_VALUES:
            value = read(name)
            if value is not None:
                if name in ("calendar", "canvas") and "items" in value:
                    if not isinstance(value["items"], list) or any(
                        not isinstance(item, dict) for item in value["items"]
                    ):
                        raise ValueError(f"无法迁移 {name}.json：items 需要是条目列表")
                    value["items"] = [strip_derived(item) for item in value["items"]]
                self._set(name, value)

        manual = read("manual") or {}
        records = manual.get("items", [])
        if not isinstance(records, list):
            raise ValueError("无法迁移 manual.json：items 需要是列表")
        seq = int(manual.get("seq") or 0)
        if records:
            did = self.device_id()
            for record in records:
                if not isinstance(record, dict) or not record.get("id"):
                    raise ValueError("无法迁移 manual.json：条目缺少 ID")
                match = re.fullmatch(rf"manual-{re.escape(did)}-(\d+)", str(record["id"]))
                if match:
                    seq = max(seq, int(match[1]))
            for record in records:
                if re.fullmatch(r"manual-\d+", str(record["id"])):
                    seq += 1
                    record.update(id=f"manual-{did}-{seq}")
                    record.setdefault("device_id", did)
                    record.setdefault("rev", 1)
                self._save_manual(record)
        self._set("manual_seq", seq)

        hides = (read("hides") or {}).get("items", {})
        if not isinstance(hides, dict):
            raise ValueError("无法迁移 hides.json：items 需要是对象")
        for rid, record in hides.items():
            if not isinstance(record, dict):
                raise ValueError("无法迁移 hides.json：隐藏记录需要是对象")
            self._save_hide({**record, "id": rid})

    def device_id(self):
        doc = self._get("device") or {}
        did = str(doc.get("id") or "").strip()
        if did:
            return did
        with self.transaction():
            doc = self._get("device") or {}
            did = str(doc.get("id") or "").strip()
            if not did:
                did = secrets.token_hex(4)
                self._set("device", {"id": did, "created_at": _now_iso()})
            return did

    @staticmethod
    def _read_export(path):
        try:
            with open(path, encoding="utf-8") as source:
                return json.load(source)
        except (OSError, ValueError):
            return None

    # ------------------------------------------------------------ 日历导入
    def calendar_snapshot(self):
        """原始快照（事实层）。同步和状态接口读它。"""
        return self._get("calendar") or {}

    def calendar_items(self):
        """给页面/命令行用的条目：派生字段按**现在**重算。"""
        return [decorate(i) for i in (self.calendar_snapshot().get("items") or [])]

    def calendar_meta(self):
        s = self.calendar_snapshot()
        return {
            "imported_at": s.get("imported_at"),
            "exported_at": s.get("exported_at"),
            "filename": s.get("filename"),
            "count": len(s.get("items") or []),
            "stats": s.get("stats") or {},
            "source_device": s.get("source_device"),
        }

    def replace_calendar(self, exported_at, items, source_device=None):
        """整份替换日历快照。同步收下对端那份时走这里，不经过陈旧判断。

        调用方（sync）已经比较过 exported_at，这里不再判新旧——
        再判一次反而会把"对端明确更新"的情况挡掉。
        """
        with self.transaction():
            snap = {
                "exported_at": _as_iso(exported_at),
                "timestamp_origin": (f"同步自另一台设备（{source_device}）"
                                     if source_device else "同步自另一台设备"),
                "imported_at": _now_iso(),
                "filename": None,
                "source_device": source_device,
                "stats": {"synced": True},
                "items": [strip_derived(i) for i in (items or [])],
            }
            self._set("calendar", snap)
            return snap

    def import_payload(self, raw, filename=None, force=False, fallback_mtime=None):
        """收下一份交我办导出数据。

        返回一份说明：是否收下、是否因为旧而被跳过、解析到几条。
        """
        with self.transaction():
            return self._import_locked(raw, filename, force, fallback_mtime)

    def _import_locked(self, raw, filename=None, force=False,
                       fallback_mtime=None):
        """（调用方已持锁）判断新旧并把快照写下去。"""
        payload, exported_at, err = calendar_import.load_payload(raw)
        if err:
            return {"ok": False, "error": err}

        # 文件里没有 exported_at 时，退而用文件名/文件时间
        if exported_at is None:
            fallback_mtime = fallback_mtime or time.time()
            exported_at = datetime.fromtimestamp(fallback_mtime, tz=timezone.utc)
            origin = "文件时间（导出文件里没有时间戳）"
        else:
            origin = "导出文件里的 exported_at"

        old = self.calendar_snapshot()
        old_at = parse_dt(old.get("exported_at"))
        if old_at and exported_at <= old_at and not force:
            return {
                "ok": True, "stale": True,
                "message": f"这份数据（{exported_at.astimezone(CST):%m-%d %H:%M}）"
                           f"不比已导入的新，已跳过。当前用的是 "
                           f"{old_at.astimezone(CST):%m-%d %H:%M} 那一份。",
                "kept_exported_at": old.get("exported_at"),
                # 注意：这里不放顶层 stats——它是**上一次**导入的统计，
                # 放在这里会让调用方误以为本次跳过了什么。
                "count": len(old.get("items") or []),
                "calendar": self.calendar_meta(),
            }

        items, stats = calendar_import.to_schedule_items(payload)
        snap = {
            "exported_at": exported_at.isoformat(),
            "timestamp_origin": origin,
            "imported_at": _now_iso(),
            "filename": filename,
            "source_device": None,
            "stats": stats,
            "range": payload.get("range") or {},
            "keys_seen": payload.get("keys_seen") or [],
            "items": [strip_derived(i) for i in items],
        }
        self._set("calendar", snap)

        msg = f"已导入 {len(items)} 条日程"
        if old_at:
            msg += f"（替换掉 {old_at.astimezone(CST):%m-%d %H:%M} 的旧数据）"
        return {"ok": True, "stale": False, "message": msg,
                "count": len(items), "stats": stats,
                "exported_at": snap["exported_at"],
                "imported_at": snap["imported_at"], "filename": filename}

    # ------------------------------------------------------------ Canvas 缓存
    #
    # 原先 Canvas 的数据一点都不落盘，结果就是进程一重启，
    # "我还有哪些作业没交"要现场翻遍所有课程所有页；断网时更是一条都答不出来。
    # 这里存最近一次**成功**抓取的结果，只用来在抓不到时顶上，
    # 抓取动作本身仍由 server.canvas_deadlines() 负责。
    def canvas_snapshot(self):
        return self._get("canvas") or {}

    def canvas_items(self):
        return [decorate(i) for i in (self.canvas_snapshot().get("items") or [])]

    def canvas_meta(self):
        s = self.canvas_snapshot()
        return {
            "fetched_at": s.get("fetched_at"),
            "fetch_ok": bool(s.get("fetch_ok")),
            "origin_device": s.get("origin_device"),
            "count": len(s.get("items") or []),
            "saved_at": s.get("saved_at"),
        }

    def save_canvas(self, fetched_at, items, fetch_ok=True, origin_device=None):
        with self.transaction():
            snap = {
                "fetched_at": _as_iso(fetched_at),
                "fetch_ok": bool(fetch_ok),
                "origin_device": origin_device,
                "saved_at": _now_iso(),
                "items": [strip_derived(i) for i in (items or [])],
            }
            self._set("canvas", snap)
            return snap

    # ------------------------------------------------------------ 收件箱
    def inbox_files(self):
        """列出收件箱里的候选文件，按修改时间从新到旧。"""
        if not os.path.isdir(self.inbox):
            return []
        out = []
        for name in os.listdir(self.inbox):
            if not name.lower().endswith(".json"):
                continue
            path = os.path.join(self.inbox, name)
            try:
                out.append({"name": name, "path": path,
                            "mtime": os.path.getmtime(path),
                            "size": os.path.getsize(path)})
            except OSError:
                continue
        out.sort(key=lambda x: x["mtime"], reverse=True)
        return out

    def scan_inbox(self, force=False):
        """收件箱里最新的那份导进来。"""
        files = self.inbox_files()
        if not files:
            return {"ok": False,
                    "error": f"收件箱是空的：{self.inbox}",
                    "inbox": self.inbox}
        newest = files[0]
        raw = self._read_export(newest["path"])
        if raw is None:
            return {"ok": False, "error": f"{newest['name']} 不是合法的 JSON",
                    "inbox": self.inbox}
        res = self.import_payload(raw, filename=newest["name"], force=force,
                                  fallback_mtime=newest["mtime"])
        res["inbox"] = self.inbox
        res["scanned"] = newest["name"]
        return res

    def clear_inbox(self):
        for f in self.inbox_files():
            try:
                os.remove(f["path"])
            except OSError:
                pass
        return {"ok": True}

    # ------------------------------------------------------------ 演示模式
    def demo_on(self):
        """演示模式开着吗。

        只有这一个布尔标志落盘，演示条目本身每次现生成（见 demo.py），
        所以演示条目不会写入数据库。
        """
        return bool((self._get("demo") or {}).get("on"))

    def canvas_pull_state(self):
        return self._get("canvas_pull") or {}

    def set_canvas_pull_state(self, *, attempted_at, error):
        self._set("canvas_pull", {"attempted_at": _as_iso(attempted_at), "last_error": error})

    def set_demo(self, on):
        self._set("demo", {"on": bool(on)})
        return bool(on)

    # ------------------------------------------------------------ 手动录入
    @staticmethod
    def _manual_expiry(record):
        deleted_at = parse_dt(record.get("deleted_at")) or parse_dt(record.get("updated_at"))
        if record.get("deleted") and deleted_at is not None:
            return (deleted_at + MANUAL_RETENTION).timestamp()
        return None

    def _save_manual(self, record):
        with self.transaction() as db:
            db.execute("""INSERT INTO manual VALUES (?, ?, ?, ?)
                          ON CONFLICT(id) DO UPDATE SET payload = excluded.payload,
                          deleted = excluded.deleted, expires_at = excluded.expires_at""", (
                str(record["id"]), json.dumps(strip_derived(record), ensure_ascii=False),
                bool(record.get("deleted")), self._manual_expiry(record)))

    def _manual_record(self, item_id):
        with self.transaction(write=False) as db:
            row = db.execute("SELECT payload FROM manual WHERE id = ?", (str(item_id),)).fetchone()
            return json.loads(row[0]) if row else None

    def manual_items(self, include_deleted=False):
        """墓碑默认不出现，同步要看得传 include_deleted=True。"""
        where = "" if include_deleted else " WHERE deleted = 0"
        with self.transaction(write=False) as db:
            rows = db.execute("SELECT payload FROM manual" + where + " ORDER BY rowid")
            return [decorate(json.loads(row[0])) for row in rows]

    def trashed_manual(self, now=None):
        now = now or datetime.now(timezone.utc)
        with self.transaction(write=False) as db:
            rows = db.execute(
                """SELECT payload, expires_at FROM manual
                   WHERE deleted = 1 AND (expires_at IS NULL OR expires_at > ?)
                   ORDER BY expires_at, id""", (now.timestamp(),))
            return [
                {**decorate(json.loads(payload)),
                 "expires_at": datetime.fromtimestamp(expires, CST).isoformat()
                 if expires is not None else None}
                for payload, expires in rows
            ]

    def purged_manual_ids(self):
        with self.transaction(write=False) as db:
            return [row[0] for row in db.execute("SELECT id FROM purged_manual ORDER BY id")]

    def apply_manual_purges(self, item_ids):
        """只保留 ID，阻止对端重新送来旧条目。正文与标记在同一事务更新。"""
        with self.transaction() as db:
            before = db.total_changes
            db.executemany("INSERT OR IGNORE INTO purged_manual VALUES (?)",
                           ((rid,) for rid in item_ids))
            added = db.total_changes - before
            if added:
                db.execute("DELETE FROM manual WHERE id IN (SELECT id FROM purged_manual)")
            return added

    def purge_expired_manual(self, now=None):
        now = now or datetime.now(timezone.utc)
        with self.transaction() as db:
            ids = [row[0] for row in db.execute(
                "SELECT id FROM manual WHERE deleted = 1 AND expires_at <= ?",
                (now.timestamp(),))]
            if ids:
                self.apply_manual_purges(ids)
            return ids

    def add_manual(self, kind, title, *, due=None, start=None, end=None,
                   all_day=False, location="", course="", note=""):
        """手动加一条。

        kind 必须显式给出——这是这个项目的约定：
        自行录入的条目，类型由用户确认，不靠系统猜。

        两个类型各自多出来的信息不一样，所以分开收：
          deadline → ``course`` 课程名（``note`` 是老写法，仍然认）
          日程     → ``location`` 地点、``note`` 备注
        """
        kind = (kind or "").strip()
        if kind not in KINDS:
            raise ValueError(f"必须说明是 {KIND_DEADLINE} 还是 {KIND_SCHEDULE}，"
                             f"收到的是“{kind}”")
        title = (title or "").strip()
        if not title:
            raise ValueError("标题不能为空")

        with self.transaction() as db:
            seq = int(self._get("manual_seq") or 0) + 1
            did = self.device_id()
            item_id = f"manual-{did}-{seq}"
            while db.execute("SELECT id FROM manual WHERE id = ? UNION ALL "
                             "SELECT id FROM purged_manual WHERE id = ?",
                             (item_id, item_id)).fetchone():
                seq += 1
                item_id = f"manual-{did}-{seq}"
            self._set("manual_seq", seq)

            if kind == KIND_DEADLINE:
                d = parse_dt(due)
                if d is None:
                    raise ValueError("deadline 需要一个截止时间（due）")
                item = make_deadline(item_id, title, d, SRC_MANUAL,
                                     course=course or note or "",
                                     sources=["手动录入"])
            else:
                s = parse_dt(start)
                if s is None:
                    raise ValueError("日程需要一个开始时间（start）")
                item = make_schedule(item_id, title, s, parse_dt(end), SRC_MANUAL,
                                     all_day=bool(all_day), location=location or "",
                                     description=note or "", sources=["手动录入"])

            now = _now_iso()
            item["created_at"] = now
            item["updated_at"] = now
            item["rev"] = 1
            item["device_id"] = did
            item["deleted"] = False

            self._save_manual(item)
            return decorate(item)

    def delete_manual(self, item_id):
        """软删除，重复调用保留首次删除时间。"""
        with self.transaction():
            item = self._manual_record(item_id)
            if item is None:
                return {"ok": False, "error": f"没有这条手动条目：{item_id}"}
            if item.get("deleted"):
                return {"ok": True, "removed": item_id, "already": True}
            now = _now_iso()
            item.update(deleted=True, deleted_at=now, updated_at=now,
                        rev=int(item.get("rev") or 1) + 1)
            self._save_manual(item)
            return {"ok": True, "removed": item_id}

    def upsert_manual_records(self, records):
        """同步时按版本合并，已经清除的条目不再接收。"""
        with self.transaction():
            purged = set(self.purged_manual_ids())
            written = 0
            for rec in records or []:
                if not isinstance(rec, dict) or rec.get("id") in (None, ""):
                    continue
                rid = str(rec["id"])
                if rid in purged:
                    continue
                cur = self._manual_record(rid)
                if cur is None or rec_key(rec) > rec_key(cur):
                    self._save_manual(rec)
                    written += 1
            return written

    # ------------------------------------------------------------ 改一条手动条目
    # 这里只认**存储层**字段名。API 那边收的是短名（start/end/due/note），
    # 由 server.py 的 ITEM_FIELD_MAP 先转一道，别在两层各认一套。
    MANUAL_PATCH_FIELDS = ("title", "due_at", "start_at", "end_at", "all_day",
                           "location", "course", "description")
    PATCH_BY_KIND = {
        KIND_DEADLINE: ("title", "due_at", "course", "description"),
        KIND_SCHEDULE: ("title", "start_at", "end_at", "all_day", "location",
                        "course", "description"),
    }

    def update_manual(self, item_id, **fields):
        """改一条手动条目。kind 不可改。

        只在**事实层**上改字段：remaining / start_local 这些派生字段读的时候
        现算（见 model.DERIVED），这里碰它们反而会把过期的旧值写进盘。
        """
        rid = str(item_id)
        unknown = [k for k in fields if k not in self.MANUAL_PATCH_FIELDS]
        if unknown:
            raise ItemError("这些字段改不了：" + "、".join(unknown))
        if not fields:
            raise ItemError("没有要改的字段")
        with self.transaction():
            item = self._manual_record(rid)
            if item is None:
                raise ItemError(f"没有这条手动条目：{rid}", 404)
            if item.get("deleted"):
                raise ItemError("这条已经删掉了，先恢复再改", 404)
            kind = item.get("kind")
            allowed = self.PATCH_BY_KIND.get(kind) or ()
            bad = [k for k in fields if k not in allowed]
            if bad:
                raise ItemError(f"这条是「{kind}」，改不了：" + "、".join(bad))
            self._apply_manual_fields(item, fields)
            item.update(updated_at=_now_iso(), rev=int(item.get("rev") or 1) + 1)
            self._save_manual(item)
            return decorate(item)

    @staticmethod
    def _apply_manual_fields(it, fields):
        """把一批存储层字段盖到一条事实记录上，顺带校验。"""
        if "title" in fields:
            title = str(fields.get("title") or "").strip()
            if not title:
                raise ItemError("标题不能为空")
            it["title"] = title
        for key in ("course", "location", "description"):
            if key in fields:
                val = str(fields.get(key) or "").strip()
                if len(val) > 200:
                    raise ItemError("文字太长了（上限 200 字）")
                it[key] = val
        if "due_at" in fields:
            due = parse_dt(fields.get("due_at"))
            if due is None:
                raise ItemError("截止时间解析不出来，写成 2026-11-07 14:00 这样", 422)
            it["due_at"] = due.isoformat()
        if "all_day" in fields:
            it["all_day"] = bool(fields.get("all_day"))
        if "start_at" in fields or "end_at" in fields:
            start = parse_dt(fields.get("start_at")) if "start_at" in fields \
                else parse_dt(it.get("start_at"))
            if "end_at" in fields:
                end = parse_dt(fields.get("end_at"))      # 传空表示清掉结束时间
            else:
                end = parse_dt(it.get("end_at"))
            if start is None:
                raise ItemError("日程必须有开始时间", 422)
            if end is not None and end < start:
                raise ItemError("结束时间比开始时间早", 422)
            it["start_at"] = start.isoformat()
            it["end_at"] = end.isoformat() if end else None

    def restore_manual(self, item_id):
        """恢复仍在保留期内的手动条目。"""
        rid = str(item_id)
        with self.transaction():
            item = self._manual_record(rid)
            if item is None:
                return {"ok": False, "error": f"没有这条手动条目：{rid}"}
            if not item.get("deleted"):
                return {"ok": True, "restored": rid, "already": True}
            now = _now_iso()
            expires = self._manual_expiry(item)
            if expires is not None and parse_dt(now).timestamp() >= expires:
                return {"ok": False, "error": "这条手动条目已过恢复期限"}
            item.pop("deleted_at", None)
            item.update(deleted=False, updated_at=now,
                        rev=int(item.get("rev") or 1) + 1)
            self._save_manual(item)
            return {"ok": True, "restored": rid}

    # ------------------------------------------------------------ 隐藏（交我办条目）
    def _save_hide(self, record):
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO hides VALUES (?, ?, ?)", (
                str(record["id"]), json.dumps(strip_derived(record), ensure_ascii=False),
                bool(record.get("deleted"))))

    def _hide_record(self, item_id):
        with self.transaction(write=False) as db:
            row = db.execute("SELECT payload FROM hides WHERE id = ?", (item_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def hidden_ids(self):
        with self.transaction(write=False) as db:
            return {row[0] for row in db.execute("SELECT id FROM hides WHERE deleted = 1")}

    def hide_items(self, include_deleted=True):
        """全部隐藏记录（含恢复留下的版本），供同步使用。"""
        where = "" if include_deleted else " WHERE deleted = 0"
        with self.transaction(write=False) as db:
            rows = db.execute("SELECT payload FROM hides" + where + " ORDER BY id")
            return [json.loads(row[0]) for row in rows]

    def set_hidden(self, item_id):
        rid = str(item_id)
        with self.transaction():
            record = self._hide_record(rid) or {}
            if record.get("deleted"):
                return {"ok": True, "hidden": rid, "already": True}
            now = _now_iso()
            record.update(id=rid, deleted=True, deleted_at=now, updated_at=now,
                          rev=int(record.get("rev") or 0) + 1, device_id=self.device_id())
            self._save_hide(record)
            return {"ok": True, "hidden": rid, "rev": record["rev"]}

    def clear_hidden(self, item_id):
        rid = str(item_id)
        with self.transaction():
            record = self._hide_record(rid)
            if not record or not record.get("deleted"):
                return {"ok": True, "restored": rid, "already": True}
            record.pop("deleted_at", None)
            record.update(deleted=False, updated_at=_now_iso(), rev=int(record.get("rev") or 0) + 1)
            self._save_hide(record)
            return {"ok": True, "restored": rid}

    def upsert_hides(self, records):
        with self.transaction():
            written = 0
            for rec in records or []:
                if not isinstance(rec, dict) or rec.get("id") in (None, ""):
                    continue
                cur = self._hide_record(str(rec["id"]))
                if cur is None or rec_key(rec) > rec_key(cur):
                    self._save_hide(rec)
                    written += 1
            return written

    def prune_hides(self, alive_ids, keep_days=30):
        """清掉长时间未出现在交我办快照中的隐藏记录。"""
        alive = {str(x) for x in (alive_ids or [])}
        cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
        with self.transaction() as db:
            dropped = []
            for rec in self.hide_items():
                when = parse_dt(rec.get("deleted_at") or rec.get("updated_at"))
                if rec["id"] not in alive and when is not None and when < cutoff:
                    dropped.append(rec["id"])
            db.executemany("DELETE FROM hides WHERE id = ?", ((rid,) for rid in dropped))
            return dropped

    def orphan_hides(self):
        """快照里已经找不到对应条目的隐藏记录（状态接口用，只报数不清理）。"""
        alive = {str(i.get("id"))
                 for i in (self.calendar_snapshot().get("items") or [])}
        return sorted(rid for rid in self.hidden_ids() if rid not in alive)

    # ------------------------------------------------------------ 同步状态
    def sync_state(self):
        return self._get("sync") or {}

    def set_sync_state(self, **fields):
        with self.transaction():
            doc = self._get("sync") or {}
            doc.update(fields)
            self._set("sync", doc)
            return doc

    # ------------------------------------------------------------ 汇总
    def all_items(self, kind=None):
        """汇总交我办快照和手动录入。"""
        items = list(self.calendar_items()) + list(self.manual_items())
        if kind:
            items = [i for i in items if i.get("kind") == kind]
        return sort_items(items)

    def effective_items(self, kind=None):
        """查询结果用的条目：把被隐藏的交我办条目剔掉。

        **必须**在 in_window() 过滤之前调用（server.py 里就是这么用的）：
        顺序反了，隐藏的条目会在按时间窗筛完之后再被剔掉，
        数出来的数量、以及"这一窗里有没有内容"的判断都会错。
        """
        items = self.all_items(kind=kind)
        hidden = self.hidden_ids()
        if not hidden:
            return items
        return [i for i in items if str(i.get("id")) not in hidden]

    def get_item(self, item_id):
        """按 id 找一条，交我办快照与手动条目里都找。找不到返回 None。

        删除/隐藏过的也找得到——恢复、幂等判断都要靠它。
        """
        rid = str(item_id)
        with self.transaction(write=False):
            for it in self.calendar_snapshot().get("items") or []:
                if str(it.get("id")) == rid:
                    return decorate(it)
            item = self._manual_record(rid)
            return decorate(item) if item is not None else None

    def hidden_calendar_items(self):
        """被隐藏的交我办条目（网页上的「已隐藏」列表与恢复用）。"""
        hidden = self.hidden_ids()
        if not hidden:
            return []
        items = [decorate(i) for i in (self.calendar_snapshot().get("items") or [])
                 if str(i.get("id")) in hidden]
        return sort_items(items)

    def pending_manual_deadlines(self):
        return [i for i in self.manual_items() if i.get("kind") == KIND_DEADLINE]
