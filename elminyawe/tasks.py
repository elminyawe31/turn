# ============================================================
#  ELMINYAWE async task API (v4.0.0)
#  task API with a richer envelope:
#    POST /task {url, sitekey?, ...}  -> 202 {"task_id": ...}
#    GET  /result?task_id=...         -> poll until the token is ready
#    GET  /tasks                      -> tracked tasks overview
#  v4.0.0: task workers submit into the browser pool instead of
#  spawning their own browser; TASK_WAIT still bounds how long a
#  task may wait for a free slot.
# ============================================================
from __future__ import annotations

import logging
import re
import threading
import uuid

from . import config, orchestrator
from .responses import error_body
from .util import now_ms

log = logging.getLogger("elminyawe.api")

_TASKS = {}
_TASKS_LOCK = threading.Lock()


def _task_cleanup():
    """Drop finished tasks older than the TTL."""
    now = now_ms()
    with _TASKS_LOCK:
        expired = [tid for tid, t in _TASKS.items()
                   if t.get("finished_at")
                   and now - t["finished_at"] > config.TASK_TTL * 1000]
        for tid in expired:
            _TASKS.pop(tid, None)


def _task_worker(task_id, kwargs):
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
        if task is not None:
            task["status"] = "processing"
    try:
        ctype = kwargs.pop("captcha_type", None)
        if ctype:
            kwargs.pop("cdata", None)  # turnstile-only parameter
            body, _code = orchestrator.handle_captcha(
                worker_wait=config.TASK_WAIT, ctype=ctype, **kwargs)
        else:
            body, _code = orchestrator.handle(worker_wait=config.TASK_WAIT, **kwargs)
        status = "ok" if body.get("status") == "ok" else "error"
    except Exception as exc:
        log.exception("task %s failed unexpectedly", task_id)
        body = error_body(
            f"Unexpected internal error: {type(exc).__name__}: {exc}",
            now_ms(), "InternalError")
        status = "error"
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
        if task is not None:
            task["status"] = status
            task["finished_at"] = now_ms()
            task["body"] = body


def create_task(payload: dict) -> tuple:
    """Validate a solve request and queue it as a background task."""
    payload = payload or {}
    now = now_ms()
    url = payload.get("url")
    if not url or not re.match(r"^https?://", str(url).strip(), re.I):
        return (error_body("A valid 'url' (http/https) is required",
                           now, "InvalidInput"), 400)
    browser = payload.get("browser")
    if browser is not None:
        browser = str(browser).strip().lower() or None
        if browser and browser not in config.ALLOWED_BROWSERS:
            return (error_body(
                f"Unsupported browser '{browser}'; "
                f"supported: {', '.join(config.ALLOWED_BROWSERS)}",
                now, "InvalidInput"), 400)
    solve_kwargs = {
        "url": str(url).strip(),
        "captcha_type": (payload.get("type") or payload.get("captcha_type") or None),
        "sitekey": (payload.get("sitekey") or payload.get("siteKey")
                    or payload.get("site_key")),
        "action": payload.get("action"),
        "cdata": payload.get("cdata"),
        "proxy": payload.get("proxy"),
        "headless": payload.get("headless"),
        "useragent": payload.get("useragent") or payload.get("user_agent"),
        "max_timeout": payload.get("maxTimeout") or payload.get("max_timeout"),
        "attempts": payload.get("attempts"),
        "secret": payload.get("secret") or payload.get("siteverify_secret"),
        "browser": browser,
    }
    task_id = str(uuid.uuid4())
    ctype = solve_kwargs.get("captcha_type")
    with _TASKS_LOCK:
        _TASKS[task_id] = {
            "status": "queued",
            "url": solve_kwargs["url"],
            "created_at": now,
            "finished_at": None,
            "body": None,
        }
    threading.Thread(target=_task_worker,
                     args=(task_id, solve_kwargs), daemon=True).start()
    _task_cleanup()
    body = {
        "task_id": task_id,
        "status": "queued",
        "message": "task accepted; poll GET /result?task_id=<task_id> for the token",
        "start_timestamp": now,
        "end_timestamp": now,
        "version": config.VERSION,
        "task": {
            "url": solve_kwargs["url"],
            "type": ctype or "turnstile",
            "sitekey": solve_kwargs["sitekey"] or "auto_detect",
            "browser": browser or config.BROWSER_DEFAULT,
            "created_at": now,
        },
    }
    return body, 202


def task_view(task_id) -> tuple:
    with _TASKS_LOCK:
        task = _TASKS.get(str(task_id).strip())
        if task is None:
            return (error_body("Unknown or expired task_id",
                               now_ms(), "TaskNotFound"), 404)
        if task["body"] is not None:
            out = {"task_id": task_id}
            out.update(task["body"])
            return out, 200
        return {
            "task_id": task_id,
            "status": task["status"],
            "message": "solve in progress; poll GET /result?task_id=<task_id>",
            "start_timestamp": task["created_at"],
            "version": config.VERSION,
        }, 200


def list_tasks() -> dict:
    with _TASKS_LOCK:
        items = [{
            "task_id": tid,
            "status": t["status"],
            "url": t["url"],
            "created_at": t["created_at"],
            "finished_at": t["finished_at"],
        } for tid, t in _TASKS.items()]
    items.sort(key=lambda x: x["created_at"], reverse=True)
    active = sum(1 for i in items if i["status"] in ("queued", "processing"))
    return {
        "status": "ok",
        "active_tasks": active,
        "total_tracked": len(items),
        "version": config.VERSION,
        "tasks": items[:50],
    }
