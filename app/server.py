#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""“奶我助” 第一步 · 本地网页版

运行：
    .venv/bin/python app/server.py
然后浏览器打开 http://127.0.0.1:5173

默认只监听本机回环地址；要让手机或另一台机器访问，
用 --host 0.0.0.0 并且先设一个访问口令（没口令就拒绝启动）。
访问令牌只存在你自己的机器上，也不会跟着同步跑出去。

数据有三个来源，网页这边全都汇到一起按时间顺序展示：
    Canvas（oc.sjtu.edu.cn） → 截止（deadline），走访问令牌
    交我办日历               → 日程，走浏览器导出脚本 + 本机导入
    网页 / 语音自行录入      → 两种都行，录入时自己说明是哪一种

两台机器之间还有一路同步，规则都在 sync.py 里。
"""
import base64
import hmac
import io
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
import zipfile
from datetime import datetime, timezone
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flask import Flask, Response, jsonify, request, send_file, send_from_directory
from requests.exceptions import RequestException, Timeout

import config
import demo
import model
from canvas_client import CanvasClient, CanvasError
from ddl_service import DDLService
from store import ItemError, Store
import query as q
import remind as remind_mod
import sync as sync_mod

import console        # noqa: E402

console.setup()

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# 浏览器端的东西都在 tools/browser/：
#   naiwozhu.user.js             一份脚本，三种装法（扩展 / 管理器 / 控制台）都用它
#   manifest.json background.js  「奶我助」自带的 Chrome 扩展
BROWSER_DIR = os.path.join(ROOT, "tools", "browser")
EXPORT_SCRIPT = os.path.join(BROWSER_DIR, "naiwozhu.user.js")
EXTENSION_ZIP = "naiwozhu-extension.zip"

CANVAS_PULL_INTERVAL = max(1, int(os.environ.get(
    "NAIWOZHU_CANVAS_PULL_INTERVAL", os.environ.get("NAIWOZHU_CACHE_TTL", "900"))))
MAINTENANCE_INTERVAL = 60

app = Flask(__name__, static_folder=os.path.join(HERE, "static"),
            static_url_path="/static")
app.config["JSON_AS_ASCII"] = False
# 同步包不该有这么大。给个上限，免得一个坏请求把内存吃光。
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
try:                       # Flask 2.3+ 的新写法
    app.json.ensure_ascii = False
except Exception:
    pass

store = Store()

# 实际监听的地址。默认只监听本机；要让手机/树莓派访问时才改成 0.0.0.0。
# 状态接口靠它决定页脚怎么说，main() 启动时覆盖。
BIND = {"host": "127.0.0.1", "port": 5173}

# 同步线程在"本机数据变了"时被这个事件叫醒，不用等满一个间隔。
_wake = threading.Event()


# ---------------------------------------------------------------- 访问口令
def _is_loopback_client():
    """这次请求是不是本机发起的。"""
    return (request.remote_addr or "").strip() in ("127.0.0.1", "::1", "localhost", "")


def _client_key():
    return (request.headers.get("X-Access-Key")
            or request.args.get("key")
            or request.cookies.get("naiwozhu_key")
            or "").strip()


@app.before_request
def _guard_api():
    """只拦 /api/*。

    页面本身、静态文件、导出脚本不拦：它们不含个人数据；而且不先让页面
    加载出来，JS 就没机会提示你输入口令。

    本机访问一律放行——单机使用时不该还要输口令。一旦监听地址不是回环，
    就必须有口令，没设的话直接拒绝，宁可不服务也不裸奔。
    """
    if not request.path.startswith("/api/"):
        return None
    if _is_loopback_client():
        return None
    key = (config.load().get("access_key") or "").strip()
    if not key:
        return jsonify({
            "ok": False,
            "error": "这台机器还没设访问口令，所以不对外提供数据。"
                     "先在本机上打开设置页，生成一个「访问口令」。",
        }), 403
    if not hmac.compare_digest(_client_key(), key):
        return jsonify({"ok": False, "need_key": True,
                        "error": "访问口令不对。两台的「访问口令」要填同一个。"}), 401
    return None


# ---------------------------------------------------------------- Canvas 快照
_canvas_pull_lock = threading.Lock()
_canvas_wake = threading.Event()
_CANVAS_FAILURE_TEXT = {
    "auth": "没有权限，请检查 Canvas 令牌",
    "timeout": "拉取超时",
    "rate_limited": "请求被限流",
    "unavailable": "服务暂时不可用",
    "invalid_response": "返回的数据格式异常",
    "partial": "部分课程拉取失败，本次结果可能不全",
}


def _canvas_event(code, now, *, partial=False):
    return {"source": "canvas", "code": code, "occurred_at": now.isoformat(),
            "retryable": code in ("timeout", "rate_limited", "unavailable"),
            "partial": partial}


def pull_canvas():
    """后台和手动刷新共用。拉取网络数据时不持有数据库事务。"""
    if not _canvas_pull_lock.acquire(blocking=False):
        return
    try:
        cfg = config.load()
        if not cfg["token"] or store.demo_on():
            return

        now = datetime.now(timezone.utc)
        items, error = [], None
        try:
            client = CanvasClient(cfg["base"], cfg["token"])
            try:
                svc = DDLService(client)
                items = svc.pending(show_all=False)
                skipped = getattr(svc, "skipped", [])
                if skipped:
                    codes = {rec.get("code") for rec in skipped}
                    code = next(iter(codes)) if len(codes) == 1 else "unavailable"
                    error = _canvas_event(code or "unavailable", now, partial=True)
            finally:
                client.s.close()
        except CanvasError as exc:
            error = _canvas_event(exc.code, now)
        except Timeout:
            error = _canvas_event("timeout", now)
        except RequestException:
            error = _canvas_event("unavailable", now)
        except (AttributeError, KeyError, TypeError, ValueError):
            error = _canvas_event("invalid_response", now)

        with store.transaction():
            latest = config.load()
            if store.demo_on() or (latest["token"], latest["base"]) != (cfg["token"], cfg["base"]):
                return
            if error is None:
                current = store.canvas_meta()
                fetched = model.parse_dt(current["fetched_at"])
                if not current["fetch_ok"] or fetched is None or now >= fetched:
                    store.save_canvas(now, items, origin_device=store.device_id())
            store.set_canvas_pull_state(attempted_at=now, error=error)
        if error is None:
            _wake.set()
    finally:
        _canvas_pull_lock.release()


def _stale_text(seconds):
    if seconds is None:
        return "上次抓到的"
    if seconds < 60:
        return f"{seconds} 秒前的"
    if seconds < 3600:
        return f"{seconds // 60} 分钟前的"
    if seconds < 86400:
        return f"{seconds // 3600} 小时前的"
    return f"{seconds // 86400} 天前的"


def _canvas_age(fetched_at):
    fetched = model.parse_dt(fetched_at)
    return max(0, int((datetime.now(timezone.utc) - fetched).total_seconds())) if fetched else None


def canvas_deadlines():
    items, warning, _, _ = canvas_deadlines_detail()
    return items, warning


def canvas_deadlines_detail():
    """普通请求读取最近一次完整快照，空快照也是有效数据。"""
    with store.transaction(write=False):
        snap = store.canvas_snapshot()
        error = store.canvas_pull_state().get("last_error")
        valid = bool(snap.get("fetch_ok"))
        source = "none"
        if valid:
            origin = snap.get("origin_device")
            source = "disk_local" if not origin or origin == store.device_id() else "disk_peer"
    if error:
        code = "partial" if error["partial"] else error["code"]
        reason = "Canvas " + _CANVAS_FAILURE_TEXT.get(code, _CANVAS_FAILURE_TEXT["unavailable"])
    elif not config.load()["token"]:
        reason = "本机未配置 Canvas 令牌"
    elif not valid:
        reason = "Canvas 尚未取得完整快照"
    else:
        reason = None

    if not valid:
        return [], f"{reason}，暂时无法查询 Canvas。", source, None
    age = _canvas_age(snap.get("fetched_at"))
    if reason:
        warning = f"{reason}。现在使用{_stale_text(age)}完整缓存。"
    elif age is not None and age >= CANVAS_PULL_INTERVAL:
        warning = f"当前使用{_stale_text(age)}Canvas 缓存。"
    else:
        warning = None
    items = [model.decorate(item) for item in (snap.get("items") or [])]
    return items, warning, source, age


def _maintenance_loop():
    """维护与网络拉取分开，回收站的到期清理无需等待云端。"""
    while True:
        try:
            if store.purge_expired_manual():
                _wake.set()
        except Exception:
            app.logger.exception("手动条目到期清理失败")
        time.sleep(MAINTENANCE_INTERVAL)


def _canvas_loop():
    while True:
        _canvas_wake.clear()
        try:
            pull_canvas()
        except Exception:
            app.logger.exception("Canvas 后台拉取失败")
        _canvas_wake.wait(timeout=CANVAS_PULL_INTERVAL)


# ---------------------------------------------------------------- 工具
def in_window(item, span=None, course_kw=None):
    """两类条目共用的筛选：时间区间 + 课程关键词。

    span 是 (起, 止) 半开区间，None 表示不限时间。

    两类的规则不一样，是有意的：

      deadline —— 截止时刻落在区间里，**或者已经过期还没交**。
                  过期的永远列出来：选「今天」如果把上周没交的作业藏起来，
                  「我还有哪些作业没交」这句就白问了。
      日程     —— 和区间**有交集**，且还没结束。已经结束的不再列。

    没有时间的条目不受区间限制（现在两条数据来路都不会产生这种条目，
    这里只是不额外制造意外）。
    """
    if course_kw:
        hay = "".join(str(item.get(k) or "") for k in
                      ("course", "title", "calendar", "location"))
        if course_kw not in hay:
            return False

    now = datetime.now(timezone.utc)

    if item.get("kind") == model.KIND_SCHEDULE:
        s = model.parse_dt(item.get("start_at"))
        e = model.parse_dt(item.get("end_at")) or s
        if e is not None and e < now:
            return False
        if span is None or s is None:
            return True
        return s < span[1] and e >= span[0]

    t = model.parse_dt(item.get("due_at") or item.get("start_at"))
    if t is None or t < now:
        return True
    return span is None or span[0] <= t < span[1]


# ------------------------------------------------------- 未预料异常的最后一道网
@app.errorhandler(500)
def on_500(e):
    """任何没预料到的异常，也回 JSON。

    前端把响应一律按 JSON 解析，回 HTML 的话页面上只会出现一句
    「JSON.parse: unexpected character」，把真正的原因全遮住。
    （真机上报过这个错：Canvas 连不上 → 500 HTML → 前端只显示 JSON 解析失败。）
    """
    orig = getattr(e, "original_exception", None)
    detail = f"{type(orig).__name__}: {orig}" if orig else str(e)
    app.logger.error("未处理的异常：%s", detail)
    return jsonify({"ok": False,
                    "error": f"服务端出了个没预料到的错（{detail}）。"
                             "跑服务的那个终端里有完整 traceback。"}), 500


# ---------------------------------------------------------------- 页面
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


def _now_iso():
    return datetime.now(timezone.utc).astimezone(model.CST).isoformat()


def _host_is_loopback():
    return BIND["host"] in ("127.0.0.1", "localhost", "::1")


@app.get("/api/status")
def api_status():
    cfg = config.load()
    with store.transaction(write=False):
        canvas_meta = store.canvas_meta()
        pull_state = store.canvas_pull_state()
    age = _canvas_age(canvas_meta["fetched_at"]) if canvas_meta["fetch_ok"] else None
    key_set = bool((cfg.get("access_key") or "").strip())
    return jsonify({
        "has_token": bool(cfg["token"]),
        "base": cfg["base"],
        "token_source": cfg["source"],
        "help": q.HELP_TEXT,
        "kinds": list(model.KINDS),
        "calendar": store.calendar_meta(),
        "inbox": store.inbox,
        "manual_count": len(store.manual_items()),
        "hidden_count": len(store.hidden_ids()),
        "orphan_hides": store.orphan_hides(),
        "has_export_script": os.path.exists(EXPORT_SCRIPT),
        # 自查扩展：目录路径直接给网页，「加载已解压的扩展程序」时选它
        "extension_dir": BROWSER_DIR,
        "has_extension": os.path.isfile(os.path.join(BROWSER_DIR, "manifest.json")),
        "extension_zip": "/" + EXTENSION_ZIP,
        # 「首次配置」是否完成。三种情况都算：交我办导进来过（哪怕 0 条）、
        # 或者配了令牌且填了对端地址（树莓派就是这么进来的——它没有交我办数据，
        # 第一次同步之后快照才会有，不能让它卡在配置页上）。
        "configured": bool(store.calendar_snapshot())
                      or bool(cfg["token"] and cfg.get("sync_peer")),
        # 演示模式
        "demo": store.demo_on(),
        "demo_banner": demo.BANNER,
        "demo_count": len(demo.items()),
        # Canvas 缓存
        "cache_ttl": CANVAS_PULL_INTERVAL,
        "cache_age": round(age, 1) if age is not None else None,
        "canvas": {
            "meta": canvas_meta,
            "stale_seconds": age,
            "last_success_at": canvas_meta["fetched_at"] if canvas_meta["fetch_ok"] else None,
            "last_attempt_at": pull_state.get("attempted_at"),
            "last_error": pull_state.get("last_error"),
        },
        # 这台机器是谁、怎么被访问的
        "device_id": store.device_id(),
        "bind": {"host": BIND["host"], "port": BIND["port"],
                 "loopback_only": _host_is_loopback()},
        "access": {"has_key": key_set,
                   "client_loopback": _is_loopback_client()},
        # 到点提醒（判定在服务端，念的时机在终端；见 docs/交接_自动提醒.md）
        "remind": remind_mod.settings(cfg),
        # 两台机器同步
        "sync": {
            "peer": cfg.get("sync_peer") or "",
            "interval": cfg.get("sync_interval"),
            "state": store.sync_state(),
        },
    })



@app.post("/api/demo")
def api_demo():
    """开关演示模式。

    只把布尔标志写入 SQLite，演示条目每次现生成，
    所以演示数据永远不会混进真实记录。
    """
    body = request.get_json(silent=True) or {}
    on = bool(body.get("on"))
    store.set_demo(on)
    if not on:
        _canvas_wake.set()
    return jsonify({"ok": True, "demo": on,
                    "count": len(demo.items()) if on else 0,
                    "banner": demo.BANNER if on else ""})


@app.post("/api/token")
def api_token():
    body = request.get_json(silent=True) or {}
    tok = (body.get("token") or "").strip()
    if not tok:
        return jsonify({"ok": False, "error": "令牌为空"}), 400
    try:
        # 先验证再保存，避免存进一个错的
        client = CanvasClient(config.load()["base"], tok)
        me = client.me()
    except CanvasError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    path = config.save_token(tok, config.load()["base"])
    _canvas_wake.set()
    return jsonify({"ok": True, "name": me.get("name"),
                    "login_id": me.get("login_id"), "path": path})


# ---------------------------------------------------------------- 交我办导入
@app.post("/api/import")
def api_import():
    """收一份交我办导出数据。

    两种送法都行：
      · 网页上拖文件进来 → {payload: {...}, filename: "..."}
      · 直接给收件箱路径 → {scan: true}
    """
    body = request.get_json(silent=True) or {}

    if body.get("scan"):
        return jsonify(store.scan_inbox(force=bool(body.get("force"))))

    payload = body.get("payload")
    if payload is None:
        return jsonify({"ok": False,
                        "error": "没有收到数据。拖一个由导出脚本生成的 JSON 文件进来。"}), 400
    res = store.import_payload(payload, filename=body.get("filename"),
                               force=bool(body.get("force")))
    if res.get("ok") and not res.get("stale"):
        _wake.set()             # 有新数据，同步线程不用等满一个间隔
        pruned = _prune_hides()  # 快照整份换了，被删掉的课留下的隐藏记录可以清
        if pruned:
            res["pruned_hides"] = pruned
    return jsonify(res), (200 if res.get("ok") else 400)


@app.post("/api/import/clear")
def api_import_clear():
    return jsonify(store.clear_inbox())


@app.get("/api/export-script")
def api_export_script():
    """把浏览器导出脚本原文给网页，方便一键复制。"""
    if not os.path.exists(EXPORT_SCRIPT):
        return jsonify({"ok": False, "error": "找不到导出脚本文件"}), 404
    with open(EXPORT_SCRIPT, encoding="utf-8") as f:
        return jsonify({"ok": True, "code": f.read(),
                        "path": os.path.relpath(EXPORT_SCRIPT, ROOT)})


@app.get("/naiwozhu.user.js")
def userscript():
    """把同一份脚本以 .user.js 提供出去。

    用户脚本管理器（Tampermonkey / Violentmonkey）会拦截 .user.js 的导航
    并弹出安装界面，所以配置页上给个链接就够了，不用让人复制几百行去粘贴。
    给控制台用的那份代码走 /api/export-script，两边是同一个文件。
    """
    if not os.path.exists(EXPORT_SCRIPT):
        return jsonify({"ok": False, "error": "找不到脚本文件"}), 404
    return send_from_directory(os.path.dirname(EXPORT_SCRIPT),
                               os.path.basename(EXPORT_SCRIPT),
                               mimetype="text/javascript")


@app.get("/" + EXTENSION_ZIP)
def extension_zip():
    """把自查扩展打包下载。

    为什么不是 .crx：Chrome 拒绝安装商店外的 .crx（CRX_REQUIRED_PROOF_MISSING），
    所以那个格式发出去也装不上。能装上的是**解压后的目录**，
    所以这里发的是 zip —— 解压出来在 chrome://extensions 里「加载已解压的扩展程序」。

    配置页上其实直接给目录路径更省事（同一台机器的话连下载都不用）。
    这个 zip 是给"想把扩展放到别处 / 发给别人"的场合。
    """
    if not os.path.isdir(BROWSER_DIR):
        return jsonify({"ok": False, "error": "找不到扩展目录"}), 404
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(os.listdir(BROWSER_DIR)):
            path = os.path.join(BROWSER_DIR, name)
            if os.path.isfile(path) and not name.startswith("."):
                z.write(path, os.path.join("naiwozhu-extension", name))
    buf.seek(0)
    return send_file(buf, mimetype="application/zip",
                     as_attachment=True, download_name=EXTENSION_ZIP)


# ---------------------------------------------------------------- 手动录入
@app.get("/api/manual")
def api_manual_list():
    return jsonify({"ok": True, "items": store.manual_items()})


@app.post("/api/manual")
def api_manual_add():
    body = request.get_json(silent=True) or {}
    try:
        item = store.add_manual(
            body.get("kind"), body.get("title"),
            due=body.get("due"), start=body.get("start"), end=body.get("end"),
            all_day=body.get("all_day"), location=body.get("location"),
            course=body.get("course"), note=body.get("note"),
        )
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    _wake.set()
    return jsonify({"ok": True, "item": item})


@app.delete("/api/manual/<item_id>")
def api_manual_delete(item_id):
    res = store.delete_manual(item_id)
    if res.get("ok"):
        _wake.set()
    return jsonify(res), (200 if res.get("ok") else 404)


# ---------------------------------------------------------------- 条目 改 / 删 / 隐藏
# API 收短名（和 POST /api/manual 的既有习惯一致），进存储层之前换成存储字段名。
# 两层各认一套名字是最容易出错的地方：in_window() 读的是 start_at/end_at，
# 写进一个叫 start 的字段等于没改。
ITEM_FIELD_MAP = {
    "title": "title",
    "start": "start_at",
    "end": "end_at",
    "due": "due_at",
    "location": "location",
    "course": "course",
    "note": "description",
    "all_day": "all_day",
}

# 写接口统一带这一句给终端拿去播报，别把「只在本机生效」硬编码在话术里。
LOCAL_ONLY = {"local_only": True,
              "tip": "只在本机生效；交我办里的课表还是原样"}


def _item_source(item_id):
    """按 id 前缀判断来源。交我办是 cal-*，手动录入是 manual-*。"""
    if item_id.startswith("manual-"):
        return "manual"
    if item_id.startswith("cal-"):
        return "calendar"
    return "other"


def _item_flags(item, source=None):
    """给条目补两个前端要用的布尔值，省得前端去猜 id 前缀。"""
    src = source or _item_source(str(item.get("id") or ""))
    item["editable"] = src == "manual"
    item["hideable"] = src == "calendar"
    return item


def _item_error(msg, status=400):
    return jsonify({"ok": False, "error": msg}), status


def _prune_hides():
    """快照被整份替换之后清一次孤儿隐藏记录。失败不影响主流程。"""
    try:
        alive = [i.get("id") for i in (store.calendar_snapshot().get("items") or [])]
        return store.prune_hides(alive)
    except Exception:            # noqa: BLE001
        return []


@app.get("/api/items")
def api_items():
    """条目列表（已合并隐藏）。

    hidden=1 返回隐藏的交我办日程，trashed=1 返回仍可恢复的手动条目。
    """
    if request.args.get("trashed") == "1":
        items = store.trashed_manual()
        return jsonify(ok=True, items=items, count=len(items))
    if str(request.args.get("hidden") or "").lower() in ("1", "true", "yes"):
        items = store.hidden_calendar_items()
        for it in items:
            it["hidden"] = True
            it["editable"] = False
            it["hideable"] = True
        return jsonify({"ok": True, "items": items, "count": len(items),
                        "hidden_count": len(items)})

    kind = (request.args.get("kind") or "").strip() or None
    if kind and kind not in model.KINDS:
        return _item_error(f"不认识的问题类型：{kind}")
    items = [_item_flags(it) for it in store.effective_items(kind=kind)]
    return jsonify({"ok": True, "items": items, "count": len(items),
                    "hidden_count": len(store.hidden_ids())})


@app.patch("/api/item/<item_id>")
def api_item_patch(item_id):
    """改一条。只放行手动录入的条目。"""
    item_id = str(item_id)
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return _item_error("请求体要是一个 JSON 对象")
    if "kind" in body:
        return _item_error("条目的类型不能改；要换类型就删掉重新录一条")
    if not body:
        return _item_error("没有要改的字段")
    fields = {}
    for key, val in body.items():
        name = ITEM_FIELD_MAP.get(key)
        if name is None:
            return _item_error(f"这个字段改不了：{key}")
        fields[name] = val

    src = _item_source(item_id)
    if src == "calendar":
        if store.get_item(item_id) is None:
            return _item_error(f"没有这条：{item_id}", 404)
        return jsonify({
            "ok": False,
            "code": "readonly_source",
            "error": "交我办里的课表不能在本机改时间。要改期，"
                     "把原来那条隐藏，再手动加一条新的。",
            "hint": "DELETE /api/item/<id> 隐藏原条目，"
                    "POST /api/manual 新增一条",
        }), 409
    if src != "manual":
        return _item_error("截止时间以 Canvas 为准，这里不能改", 409)

    try:
        item = store.update_manual(item_id, **fields)
    except ItemError as e:
        return _item_error(str(e), e.status)
    _wake.set()
    return jsonify({"ok": True, "item": _item_flags(item, "manual"),
                    "effective": LOCAL_ONLY})


@app.delete("/api/item/<item_id>")
def api_item_delete(item_id):
    """删一条：手动条目留墓碑，交我办条目写隐藏记录。"""
    item_id = str(item_id)
    src = _item_source(item_id)
    if src == "manual":
        res = store.delete_manual(item_id)
        if not res.get("ok"):
            return jsonify(res), 404
        _wake.set()
        return jsonify({**res, "effective": LOCAL_ONLY})
    if src == "calendar":
        if store.get_item(item_id) is None:
            return _item_error(f"没有这条：{item_id}", 404)
        res = store.set_hidden(item_id)
        _wake.set()
        return jsonify({**res, "effective": LOCAL_ONLY})
    return _item_error("截止时间以 Canvas 为准，这里不能删；"
                       "要它别出现就用网页上的时间筛选", 409)


@app.post("/api/item/<item_id>/restore")
def api_item_restore(item_id):
    """撤销删除 / 撤销隐藏。"""
    item_id = str(item_id)
    src = _item_source(item_id)
    if src == "manual":
        res = store.restore_manual(item_id)
    elif src == "calendar":
        if store.get_item(item_id) is None:
            return _item_error(f"没有这条：{item_id}", 404)
        res = store.clear_hidden(item_id)
    else:
        return _item_error("截止时间以 Canvas 为准，这里不用恢复", 409)
    if not res.get("ok"):
        return jsonify(res), 404
    _wake.set()
    return jsonify({**res, "effective": LOCAL_ONLY})


# ---------------------------------------------------------------- 两台机器同步
def _sync_pull(peer=None, key=None):
    """向对端同步一次，并记录同步结果。失败抛 SyncError。"""
    cfg = config.load()
    peer = (peer or cfg.get("sync_peer") or "").strip()
    if not peer:
        raise sync_mod.SyncError("还没填对端地址。"
                                 "在设置页的「两台机器同步」里填上再点同步。")
    key = (cfg.get("access_key") or "") if key is None else key
    try:
        res = sync_mod.run_once(store, peer, key.strip())
    except sync_mod.SyncError as e:
        store.set_sync_state(last_attempt=_now_iso(), last_ok=False,
                             last_error=str(e), peer=peer)
        raise
    store.set_sync_state(
        last_attempt=_now_iso(), last_ok=True, last_error="", peer=peer,
        last_result=res.get("changes"), last_written=res.get("written"),
        peer_device=res.get("peer_device"), skew_seconds=res.get("skew_seconds"),
    )
    return res


@app.post("/api/sync")
def api_sync_recv():
    """收下对端推来的一包：并进本机，再把并完的这一包回给它。

    鉴权由 _guard_api 统一管；本机发起的同步也走这里（自环是幂等的）。
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "同步包不合法：不是一个 JSON 对象"}), 400
    try:
        merged, changes = sync_mod.handle_incoming(store, body)
    except sync_mod.SyncError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    _prune_hides()
    skew = sync_mod.clock_skew_seconds(body)
    store.set_sync_state(last_attempt=_now_iso(), last_ok=True, last_error="",
                         last_received=changes, peer_device=body.get("device_id"),
                         skew_seconds=skew)
    return jsonify({"ok": True, "bundle": merged, "changes": changes,
                    "device_id": store.device_id(),
                    "skew_seconds": skew})


@app.post("/api/sync/now")
def api_sync_now():
    """手动触发一次：向配置好的（或请求里给的）对端同步。"""
    body = request.get_json(silent=True) or {}
    peer = (body.get("peer") or "").strip() or None
    try:
        res = _sync_pull(peer=peer)
    except sync_mod.SyncError as e:
        return jsonify({"ok": False, "error": str(e),
                        "state": store.sync_state()}), 400
    return jsonify({"ok": True, "result": res, "state": store.sync_state()})


@app.post("/api/sync/settings")
def api_sync_settings():
    """保存对端地址 / 访问口令 / 间隔。口令可以现场生成一个。"""
    body = request.get_json(silent=True) or {}
    changed = {}

    if body.get("generate_key"):
        changed["access_key"] = config.save_access_key()
    elif "access_key" in body:
        val = (body.get("access_key") or "").strip()
        if val:
            changed["access_key"] = config.save_access_key(val)

    if "peer" in body:
        peer = (body.get("peer") or "").strip()
        if peer and not peer.startswith(("http://", "https://")):
            return jsonify({"ok": False,
                            "error": "对端地址要以 http:// 开头，"
                                     "例如 http://192.168.1.23:5173"}), 400
        changed["peer"] = config.save_peer(peer)

    if "interval" in body:
        try:
            changed["interval"] = config.save_interval(int(body.get("interval")))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "间隔要写整数秒"}), 400

    fresh = config.load()
    if fresh.get("sync_peer"):
        # 刚配上地址就开始自动同步，不用重启服务。
        # 线程每轮重读配置，所以之后改地址/改间隔都跟着变。
        start_sync_thread()
    return jsonify({
        "ok": True,
        "peer": fresh.get("sync_peer") or "",
        "interval": fresh.get("sync_interval"),
        "has_key": bool((fresh.get("access_key") or "").strip()),
        "access_key": changed.get("access_key"),
    })


# 网页每轮使用独立终端进程。对话状态只在服务端保存，确认令牌只可使用一次。
_voice_lock = threading.Lock()
_voice_workers = threading.BoundedSemaphore(4)
_voice_sessions = {}


@app.route("/api/voice/settings", methods=["GET", "POST"])
def api_voice_settings():
    if request.method == "POST":
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(ok=False, error="请发送 JSON 配置。"), 400
        changes = {}
        for name, value in body.items():
            if (name not in config.VOICE_FIELDS or not isinstance(value, str)
                    or len(value) > 2048 or any(ord(char) < 32 for char in value)):
                return jsonify(ok=False, error="语音助手配置格式有误。"), 400
            if value.strip():
                changes[name] = value.strip()
        current = config.voice_settings()
        old_provider = current["CLOUD_ASR_PROVIDER"] or "baidu"
        provider = changes.get("CLOUD_ASR_PROVIDER", old_provider)
        if "CLOUD_ASR_PROVIDER" in changes and provider not in ("baidu", "openai"):
            return jsonify(ok=False, error="请选择百度或 OpenAI 兼容 ASR。"), 400
        if provider != old_provider:
            if not changes.get("CLOUD_ASR_KEY") or (provider == "baidu" and not changes.get("CLOUD_ASR_SECRET")):
                return jsonify(ok=False, error="切换 ASR 供应商时，请填写该供应商的密钥。"), 400
        for field, key, label in (("LLM_BASE_URL", "LLM_API_KEY", "LLM"),
                                  ("CLOUD_ASR_BASE", "CLOUD_ASR_KEY", "ASR")):
            url = changes.get(field)
            if not url:
                continue
            try:
                target = urlsplit(url)
                valid = (target.scheme == "https" and target.hostname and not target.username
                         and not target.password and not target.query and not target.fragment
                         and not any(char.isspace() or char == "\\" for char in url))
            except ValueError:
                valid = False
            if not valid:
                return jsonify(ok=False, error=f"{label} API 地址必须是 HTTPS API 基础地址。"), 400
            changes[field] = url.rstrip("/")
            if changes[field] != current[field].rstrip("/") and not changes.get(key):
                return jsonify(ok=False, error=f"更换 {label} API 地址时，请同时填写对应的 API Key。"), 400
        if changes:
            config.save_voice_settings(changes)
    settings = config.voice_settings()
    return jsonify(ok=True,
                   fields={name: value for name, value in settings.items()
                           if name not in config.VOICE_SECRETS},
                   llm_key_set=bool(settings["LLM_API_KEY"]),
                   tts_key_set=bool(settings["MINIMAX_API_KEY"]),
                   asr_key_set=bool(settings["CLOUD_ASR_KEY"]),
                   asr_secret_set=bool(settings["CLOUD_ASR_SECRET"]),
                   asr_ready=bool(settings["CLOUD_ASR_KEY"] and
                                  (settings["CLOUD_ASR_PROVIDER"] == "openai" or
                                   settings["CLOUD_ASR_SECRET"])))


def _run_voice(payload, *, timeout):
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(BIND["host"], BIND["host"])
    if ":" in host:
        host = f"[{host}]"
    env = dict(os.environ, BACKEND_URL=f"http://{host}:{BIND['port']}",
               BACKEND_TOKEN=(config.load().get("access_key") or ""), PYTHONIOENCODING="utf-8")
    env.update({name: value for name, value in config.voice_settings().items() if value})
    return subprocess.run(
        [sys.executable, os.path.join(ROOT, "terminal", "web_turn.py"), "--text", "--no-tts"],
        input=json.dumps(payload).encode("utf-8"), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=timeout, check=True,
    )


@app.post("/api/voice/asr")
def api_voice_asr():
    max_bytes = 15 * 16000 * 2
    if request.mimetype != "application/octet-stream":
        return jsonify(ok=False, error="录音格式应为 16 kHz 单声道 PCM。"), 415
    if request.content_length is not None and request.content_length > max_bytes:
        return jsonify(ok=False, error="录音最多 15 秒。"), 413
    pcm = request.stream.read(max_bytes + 1)
    if not pcm or len(pcm) % 2 or len(pcm) > max_bytes:
        return jsonify(ok=False, error="录音为空、格式有误或超过 15 秒。"), 400
    if not _voice_workers.acquire(blocking=False):
        return jsonify(ok=False, error="助手正在忙，请稍后重试。"), 503
    try:
        run = _run_voice({"operation": "asr", "pcm": base64.b64encode(pcm).decode("ascii")},
                         timeout=55)
        result = json.loads(run.stdout)
        if not result["configured"]:
            return jsonify(ok=False, error="请先配置云端 ASR 密钥。"), 409
        if not result["text"]:
            return jsonify(ok=False, error="云端 ASR 未返回文字，请检查配置或重录。"), 502
        return jsonify(ok=True, text=result["text"])
    except subprocess.TimeoutExpired:
        return jsonify(ok=False, error="云端 ASR 超时，请重试。"), 504
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError):
        return jsonify(ok=False, error="云端 ASR 暂时不可用。"), 502
    finally:
        _voice_workers.release()


@app.post("/api/voice/tts")
def api_voice_tts():
    body = request.get_json(silent=True)
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip() or len(text) > 5000:
        return jsonify(ok=False, error="朗读文字须为 1 至 5000 字。"), 400
    if not _voice_workers.acquire(blocking=False):
        return jsonify(ok=False, error="助手正在忙，请稍后重试。"), 503
    try:
        run = _run_voice({"operation": "tts", "text": text.strip()}, timeout=30)
        return Response(run.stdout, mimetype="audio/wav", headers={"Cache-Control": "no-store"})
    except subprocess.TimeoutExpired:
        return jsonify(ok=False, error="MiniMax 朗读超时。"), 504
    except (OSError, subprocess.CalledProcessError):
        return jsonify(ok=False, error="MiniMax 朗读失败，请检查密钥、模型和音色。"), 502
    finally:
        _voice_workers.release()


@app.post("/api/voice")
def api_voice():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(ok=False, error="请发送 JSON 对话内容。"), 400
    text = body.get("text")
    token = body.get("turn")
    if (not isinstance(text, str) or not text.strip() or len(text) > 500
            or (token is not None and (not isinstance(token, str) or len(token) > 64))):
        return jsonify(ok=False, error="请输入 1 至 500 字。"), 400

    if not _voice_workers.acquire(blocking=False):
        return jsonify(ok=False, error="助手正在忙，请稍后重试。"), 503
    try:
        now = time.monotonic()
        with _voice_lock:
            for key, (expires, _) in list(_voice_sessions.items()):
                if expires <= now:
                    del _voice_sessions[key]
            state = _voice_sessions.pop(token, None)
        if token and state is None:
            return jsonify(ok=False, error="上一轮会话已结束，请重新说出完整指令。"), 409

        run = _run_voice({"text": text.strip(), "state": state[1] if state else {}}, timeout=75)
        result = json.loads(run.stdout)
        next_state = result["state"]
        next_token = None
        if any(next_state.values()):
            next_token = secrets.token_urlsafe(24)
            with _voice_lock:
                if len(_voice_sessions) >= 128:
                    _voice_sessions.pop(next(iter(_voice_sessions)))
                _voice_sessions[next_token] = (time.monotonic() + 300, next_state)
        return jsonify(ok=True, replies=result["replies"], turn=next_token,
                       step=next_state["pending"].get("step"), tts=result["tts"])
    except subprocess.TimeoutExpired:
        return jsonify(ok=False, error="助手处理超时，请先查看列表，再决定是否重试。"), 504
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError):
        app.logger.warning("网页语音助手处理失败")
        return jsonify(ok=False, error="语音助手暂时不可用。"), 502
    finally:
        _voice_workers.release()


# ---------------------------------------------------------------- 查询
@app.post("/api/query")
def api_query():
    """取数。网页下拉列表和语音两条路在这里汇合。

    网页（第一步）给的是 range / kind，值全是从下拉列表里选的；
    语音（第二步）给 text，由 query.parse 归一成同一组条件。

    返回里带上服务端**实际用的**区间和它的文字写法，页面照着显示，
    这样"页面上写的筛选条件"和"真正生效的筛选条件"不会各说一套。
    """
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    kind = body.get("kind") or None
    course = (body.get("course_kw") or "").strip() or None
    range_id = str(body.get("range") or "").strip() or None
    force_refresh = bool(body.get("refresh"))

    if kind not in (None,) + tuple(model.KINDS):
        return jsonify({"ok": False, "error": f"不认识的问题类型：{kind}"}), 400

    parsed = None
    if text:
        parsed = q.parse(text)
        if not parsed["is_query"]:
            return jsonify({"ok": True, "items": [], "parsed": parsed,
                            "demo": store.demo_on(),
                            "note": parsed["reason"], "help": q.HELP_TEXT})
        kind = kind or parsed["want_kind"]
        course = course or parsed["course_kw"]

    # 时间区间：下拉列表给的是"哪几天"，一句话给的是"从现在起多少天"
    try:
        if range_id:
            span = q.resolve_range(range_id, body.get("start"), body.get("end"))
            label = q.range_label(range_id)
        elif parsed and parsed["days"] is not None:
            span = q.span_from_days(parsed["days"])
            label = f"未来 {parsed['days']} 天"
        else:
            span, label = None, "不限时间"
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

    demo_on = store.demo_on()
    if force_refresh and not demo_on:
        pull_canvas()
    warning = None

    # 1) 本机存的：交我办日程 + 手动录入，**已剔掉被隐藏的**；
    #    演示模式下再叠上演示数据。
    #    合并必须在 in_window() 之前：隐藏要在筛选前生效，
    #    否则数出来的条数与「这一窗里还有没有内容」都会错。
    pool = list(store.effective_items())
    if demo_on:
        pool += demo.items()
    cands = [it for it in pool if not kind or it.get("kind") == kind]

    # 2) Canvas：只贡献 deadline。
    #    演示模式下整段跳过——不联网，没网也能演示。
    canvas_source = None
    canvas_stale = None
    used_canvas = not demo_on and kind in (None, model.KIND_DEADLINE)
    if used_canvas:
        got, warning, canvas_source, canvas_stale = canvas_deadlines_detail()
        cands += got

    items = model.sort_items([it for it in cands if in_window(it, span, course)])
    for it in items:
        _item_flags(it)

    # cache_age 的含义是"这次回答用到的 Canvas 数据有多旧"，
    # 这次没碰 Canvas（演示模式、或者只问日程）时就该是空。
    age = canvas_stale
    out = {"ok": True, "items": items, "parsed": parsed,
           "count": len(items), "kind": kind,
           "hidden_count": len(store.hidden_ids()),
           "trashed_count": len(store.trashed_manual()),
           "range": range_id, "range_label": label,
           "window": q.span_label(span),
           "demo": demo_on,
           "canvas_source": canvas_source,
           "canvas_stale_seconds": canvas_stale,
           "cache_age": round(age, 1) if age is not None else None}
    if warning:
        out["warning"] = warning
    if demo_on:
        out["demo_banner"] = demo.BANNER
    return jsonify(out)


# ---------------------------------------------------------------- Canvas 作业提交状态
@app.post("/api/canvas/assignment-status")
def api_canvas_assignment_status():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(ok=False, error="请提供课程名和作业名。"), 400
    course, title = body.get("course_kw"), body.get("title_kw")
    if not all(isinstance(value, str) and value.strip() for value in (course, title)):
        return jsonify(ok=False, error="请提供课程名和作业名。"), 400

    cfg = config.load()
    if store.demo_on() or not cfg["token"]:
        return jsonify(ok=True, status="unknown")

    try:
        client = CanvasClient(cfg["base"], cfg["token"])
        try:
            matches = DDLService(client).assignment_matches(course.strip(), title.strip())
        finally:
            client.s.close()
    except (CanvasError, KeyError, TypeError, ValueError):
        return jsonify(ok=True, status="unknown")

    if not matches:
        return jsonify(ok=True, status="not_found")
    if len(matches) == 1:
        match = matches[0]
        return jsonify(ok=True, status=match["status"], assignment=match)
    return jsonify(ok=True, status="ambiguous", candidates=matches)


# ---------------------------------------------------------------- 到点提醒
@app.get("/api/remind")
def api_remind():
    """现在该念什么。判定全在这边，终端只管什么时候来问。

    语音终端每隔几分钟空闲时打一次，拿到 stages 就挨个念；
    返回空列表说明「现在没到点」，不用接话。

    参数：
      stage=morning|evening|soon  只看某一个位（调试用）
      preview=1                   三个位都算一遍，不管现在几点（调试/演示用）
      limit=8                     每个位最多几条（超过的标 truncated）
      seen_soon                   可重复传，排除已播过的提前提醒

    这个接口**不发网络请求**：只用本机已存的数据（Canvas 用上次抓取的缓存），
    断网也答得出来——早上八点还没连上网的时候正是要用它的时候。
    """
    cfg = config.load()
    stage = (request.args.get("stage") or "").strip() or None
    if stage and stage not in remind_mod.STAGES:
        return _item_error(f"不认识的提醒位：{stage}（可选 {'/'.join(remind_mod.STAGES)}）")
    preview = str(request.args.get("preview") or "").lower() in ("1", "true", "yes")
    try:
        limit = int(request.args.get("limit") or 8)
    except (TypeError, ValueError):
        return _item_error("limit 要是一个整数")
    limit = max(1, min(limit, 20))

    # 已剔掉被隐藏的条目：隐藏了就不该再被念出来
    with store.transaction(write=False):
        pool = list(store.effective_items())
        demo_on = store.demo_on()
        if not demo_on and store.canvas_meta()["fetch_ok"]:
            pool += store.canvas_items()
    if demo_on:
        pool += demo.items()

    res = remind_mod.collect(pool, cfg=cfg, preview=preview, limit=limit,
                             seen_soon=request.args.getlist("seen_soon"))
    if stage:
        res["stages"] = [s for s in res["stages"] if s["stage"] == stage]
        res["due_count"] = len([s for s in res["stages"] if s["items"]])
        res["count"] = sum(s["count"] for s in res["stages"])
    res["demo"] = demo_on
    return jsonify({"ok": True, **res})


# ---------------------------------------------------------------- 后台同步
_sync_thread = None


def _sync_loop(peer=None, interval=None, key=None):
    """后台同步：先同步一次，然后等"数据变了"或者等够一个间隔。

    每一轮都重新读配置：用户在设置页把对端地址改了、或者换了口令，
    不用重启也生效。命令行的 --sync-peer / --sync-interval 优先。
    """
    while True:
        cfg = config.load()
        p = (peer or cfg.get("sync_peer") or "").strip()
        k = key if key is not None else (cfg.get("access_key") or "")
        itv = cfg.get("sync_interval") if interval is None else interval
        if p:
            try:
                _sync_pull(peer=p, key=k)
            except sync_mod.SyncError:
                pass                 # 状态已经记录，界面上能看到
            except Exception as e:   # noqa: BLE001
                try:
                    store.set_sync_state(last_attempt=_now_iso(), last_ok=False,
                                         last_error=f"{type(e).__name__}: {e}",
                                         peer=p)
                except Exception:    # noqa: BLE001
                    pass
        _wake.wait(timeout=itv if itv and itv > 0 else None)
        _wake.clear()


def start_sync_thread(peer=None, interval=None, key=None):
    """起一个守护线程做自动同步。重复调用只起一个。

    在设置页保存对端地址之后也调它一次，这样不必重启服务就能开始自动同步。
    """
    global _sync_thread
    if _sync_thread is not None:
        return _sync_thread
    _sync_thread = threading.Thread(target=_sync_loop, args=(peer, interval, key),
                                    daemon=True, name="naiwozhu-sync")
    _sync_thread.start()
    return _sync_thread


def main():
    import argparse

    ap = argparse.ArgumentParser(description="奶我助 · 本地网页版（第一步）")
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("PORT", "5173")))
    ap.add_argument("--no-browser", action="store_true",
                    help="不要自动打开浏览器（脚本化验证时用）")
    ap.add_argument("--host", default=os.environ.get("NAIWOZHU_HOST", "127.0.0.1"),
                    help="监听地址。要让手机/树莓派访问就写 0.0.0.0"
                         "（这时必须先设访问口令）")
    ap.add_argument("--sync-peer", default=os.environ.get("NAIWOZHU_SYNC_PEER", ""),
                    help="对端地址，例如 http://192.168.1.23:5173")
    ap.add_argument("--sync-interval", type=int, default=None,
                    help="自动同步间隔（秒）；0 表示只在数据变化时同步")
    ap.add_argument("--access-key", default=os.environ.get("NAIWOZHU_ACCESS_KEY", ""),
                    help="访问口令；不给就用配置里那个，配置里也没有的话"
                         "外网访问会被拒绝")
    args = ap.parse_args()

    BIND["host"], BIND["port"] = args.host, args.port
    loopback = args.host in ("127.0.0.1", "localhost", "::1")

    cfg = config.load()
    if args.access_key:
        config.save_access_key(args.access_key)
        cfg = config.load()

    key = (cfg.get("access_key") or "").strip()
    if not loopback and not key:
        print("=" * 58)
        print(f"  拒绝启动：--host {args.host} 会把服务暴露到局域网，")
        print("  但现在还没有访问口令。先做下面任一件事：")
        print("    · 在本机跑一次（默认只监听 127.0.0.1），")
        print("      在设置页点「生成口令」，再回到这里；")
        print("    · 或者加参数 --access-key <口令>；")
        print("    · 或者设环境变量 NAIWOZHU_ACCESS_KEY。")
        print("=" * 58)
        return 2

    interval = (cfg.get("sync_interval") if args.sync_interval is None
                else args.sync_interval)
    peer = (args.sync_peer or cfg.get("sync_peer") or "").strip()

    shown = "127.0.0.1" if loopback else args.host
    url = f"http://{shown}:{args.port}"
    print("=" * 58)
    print("  奶我助 · 本地网页版（第一步）")
    print(f"  请在浏览器打开： {url}")
    if loopback:
        print("  只监听本机，令牌不出你的电脑。按 Ctrl+C 退出。")
    else:
        print("  已监听局域网地址，访问要带口令（本机访问不需要）。")
        print("  按 Ctrl+C 退出。")
    print(f"  交我办导入收件箱： {store.inbox}")
    print(f"  本机设备号： {store.device_id()}")
    print(f"  访问口令： {'已设置' if key else '未设置（只有本机能访问）'}")
    if peer:
        print(f"  对端地址： {peer}"
              f"（{'每 ' + str(interval) + ' 秒' if interval else '数据变化时'} 同步）")
    else:
        print("  对端地址：未设置（不自动同步）")
    if store.demo_on():
        print("  演示模式：已开启（不联网，数据是编的）")
    print("=" * 58)

    if store.purge_expired_manual():
        _wake.set()
    threading.Thread(target=_maintenance_loop, daemon=True, name="naiwozhu-maintenance").start()
    threading.Thread(target=_canvas_loop, daemon=True, name="naiwozhu-canvas").start()
    if peer:
        start_sync_thread(args.sync_peer or None, args.sync_interval, key or None)

    if loopback and not args.no_browser and not os.environ.get("NO_BROWSER"):
        try:
            webbrowser.open(f"http://127.0.0.1:{args.port}")
        except Exception:                        # noqa: BLE001
            pass
    app.run(host=args.host, port=args.port, debug=False, threaded=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
