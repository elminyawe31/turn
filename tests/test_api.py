# API smoke tests - NO browser, NO network required.
# Run: pytest tests/test_api.py
import pytest
from fastapi.testclient import TestClient

from elminyawe import config
from elminyawe.api import app

client = TestClient(app)


def test_root():
    r = client.get("/")
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == config.SERVICE_NAME
    assert body["version"] == config.VERSION
    assert "POST /v1" in body["endpoints"]
    assert "GET/POST /clearance" in body["endpoints"]


def test_health_shape():
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["version"] == config.VERSION
    assert "browser" in body
    assert "pool" in body and "workers" in body["pool"]
    assert isinstance(body["max_concurrent"], int)


def test_v1_requires_url():
    r = client.post("/v1", json={})
    assert r.status_code == 400
    assert r.json()["status"] == "error"


def test_v1_rejects_bad_url():
    r = client.post("/v1", json={"url": "ftp://nope"})
    assert r.status_code == 400
    assert "url" in r.json()["message"].lower()


def test_v1_rejects_bad_browser():
    r = client.post("/v1", json={"url": "https://example.com", "browser": "firefox"})
    assert r.status_code == 400
    #  regression guard: the body must be a proper error envelope, not a
    #  bare int or a nested tuple that json-dumps into a weird array
    body = r.json()
    assert isinstance(body, dict)
    assert body["status"] == "error"
    assert body["error"]["type"] == "InvalidInput"
    assert "firefox" in body["message"]


def test_solve_get_missing_url_maps_to_400():
    r = client.get("/solve")
    assert r.status_code == 400


def test_task_requires_url():
    r = client.post("/task", json={})
    assert r.status_code == 400


def test_result_unknown_task_404():
    r = client.get("/result", params={"task_id": "definitely-not-a-task"})
    assert r.status_code == 404


def test_tasks_list_shape():
    r = client.get("/tasks")
    assert r.status_code == 200
    body = r.json()
    assert {"status", "active_tasks", "total_tracked", "tasks"} <= set(body)


def test_siteverify_requires_secret():
    r = client.get("/siteverify", params={"token": "0.someTokenValue"})
    assert r.status_code == 400


def test_siteverify_requires_token():
    r = client.post("/siteverify", json={"secret": "0x secretx"})
    assert r.status_code == 400


def test_clearance_requires_url():
    r = client.post("/clearance", json={})
    assert r.status_code == 400


# ---- v4.0.0 multi-captcha endpoints (validation paths, no network) ----

def test_detect_requires_url():
    r = client.get("/detect")
    assert r.status_code == 400


def test_recaptcha_v2_requires_url():
    r = client.post("/recaptcha/v2", json={})
    assert r.status_code == 400


def test_recaptcha_v3_requires_url():
    r = client.get("/recaptcha/v3")
    assert r.status_code == 400


def test_recaptcha_enterprise_requires_url():
    r = client.post("/recaptcha/enterprise", json={})
    assert r.status_code == 400


def test_hcaptcha_requires_url():
    r = client.get("/hcaptcha/solve")
    assert r.status_code == 400


def test_solve_rejects_bad_type():
    r = client.post("/v1", json={"url": "https://example.com", "type": "wordpress"})
    assert r.status_code == 400
    assert "supported" in r.json()["message"]


# ---- v4.1.0 async /task regression: the worker thread must accept the
# exact solve_kwargs dict that create_task builds (including 'attempts') ----

def _fake_success_job(monkeypatch):
    """Replace the real browser pool with an already-finished fake job."""
    import threading

    from elminyawe import orchestrator
    from elminyawe.engine import TurnstileResult

    class _Job:
        def __init__(self):
            self.done = threading.Event()
            self.done.set()
            self.cancelled = False
            self.result = TurnstileResult(
                turnstile_value="XXXX.DUMMY.TOKEN.XXXX",
                elapsed_time_seconds=0.5,
                status="success",
                reason=None,
            )

    monkeypatch.setattr(orchestrator.pool, "submit",
                        lambda params, wait: _Job())


def test_task_async_full_path_returns_token(monkeypatch):
    """POST /task -> GET /result must complete with a token. Regression for
    v4.1.0: 'attempts' inside solve_kwargs raised "handle() got an
    unexpected keyword argument" in the worker thread, so EVERY async task
    ended in an InternalError while sync paths kept working."""
    _fake_success_job(monkeypatch)
    r = client.post("/task", json={"url": "https://example.com",
                                   "sitekey": "1x00000000000000000000AA"})
    assert r.status_code == 202, r.text
    task_id = r.json().get("task_id")
    assert task_id, r.json()
    import time
    rec = {}
    for _ in range(60):
        rr = client.get("/result", params={"task_id": task_id})
        rec = rr.json()
        if rec.get("status") in ("ok", "error"):
            break
        time.sleep(0.25)
    assert rec.get("status") == "ok", rec
    env = rec.get("body") or rec
    assert env.get("status") == "ok", env
    assert env.get("result", {}).get("token") == "XXXX.DUMMY.TOKEN.XXXX"


def test_task_async_captcha_type_accepted(monkeypatch):
    """Same regression via the typed async path (type=turnstile -> 
    handle_captcha, which must also accept 'attempts')."""
    _fake_success_job(monkeypatch)
    r = client.post("/task", json={"url": "https://example.com",
                                   "sitekey": "1x00000000000000000000AA",
                                   "type": "turnstile", "attempts": 6})
    assert r.status_code == 202, r.text
    task_id = r.json().get("task_id")
    import time
    rec = {}
    for _ in range(60):
        rr = client.get("/result", params={"task_id": task_id})
        rec = rr.json()
        if rec.get("status") in ("ok", "error"):
            break
        time.sleep(0.25)
    assert rec.get("status") == "ok", rec


def test_orchestrator_signatures_accept_create_task_kwargs():
    """Signature-compatibility guard: every key create_task may put into
    solve_kwargs must be accepted by orchestrator.handle/handle_captcha."""
    import inspect

    from elminyawe import orchestrator
    required = {"url", "sitekey", "action", "cdata", "proxy", "headless",
                "useragent", "max_timeout", "secret", "browser", "attempts"}
    handle_params = set(inspect.signature(orchestrator.handle).parameters)
    captcha_params = set(
        inspect.signature(orchestrator.handle_captcha).parameters)
    assert required <= handle_params, required - handle_params
    assert required <= captcha_params, required - captcha_params
