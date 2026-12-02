"""终端云服务的结构化错误回调。"""
import json
import logging
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError


class CloudFailure(RuntimeError):
    def __init__(self, message, code="unavailable"):
        super().__init__(message)
        self.code = code


def error_code(error):
    if isinstance(error, CloudFailure):
        return error.code
    if isinstance(error, HTTPError):
        if error.code in (401, 403):
            return "auth"
        if error.code == 429:
            return "rate_limited"
        return "unavailable" if error.code >= 500 else "invalid_response"
    if isinstance(error, URLError):
        error = error.reason
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, (ValueError, KeyError, IndexError, TypeError, AttributeError)):
        return "invalid_response"
    return "unavailable"


def on_cloud_error(event):
    """默认把诊断写到终端，调用方可以替换此回调。"""
    print("[cloud]", json.dumps(event, ensure_ascii=False))


def report_cloud_error(source, error):
    code = error_code(error)
    event = {
        "source": source,
        "code": code,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "retryable": code in ("timeout", "rate_limited", "unavailable"),
    }
    try:
        on_cloud_error(event)
    except Exception:
        logging.getLogger(__name__).warning("云端诊断回调执行失败")
