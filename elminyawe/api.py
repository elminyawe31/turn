# ============================================================
#  ELMINYAWE Solver - Public API Gateway (v4.5.2)
#  Adds boot-time warmup for browser workers and proxy pool so
#  newly deployed containers are ready immediately.
# ============================================================
from contextlib import asynccontextmanager
import json
import logging
import os
import threading
from typing import Optional

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import config, diagnostics, orchestrator, pool, tasks
from .diagnostics import browser_info
from .pool import proxy_pool_refresh, proxy_pool_status  # noqa: F401

BROWSER_OK, BROWSER_DETAIL = browser_info()

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("ELMINYAWE")


class UnicodeJSONResponse(JSONResponse):
    def render(self, content) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")


@asynccontextmanager
async def _lifespan(application: FastAPI):
    """Pre-warm browser workers and start proxy pool harvesting immediately
    on container boot instead of waiting for the first user request."""
    def _warm():
        try:
            pool.start_pool()
        except Exception as exc:
            log.warning("boot worker warmup failed: %s", exc)
        try:
            pl = pool.get_proxy_pool()
            if pl is not None:
                pl.ensure()
        except Exception as exc:
            log.warning("boot proxy pool warmup failed: %s", exc)

    threading.Thread(target=_warm, daemon=True, name="boot-warmup").start()
    yield


app = FastAPI(
    title=config.SERVICE_NAME,
    version=config.VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    default_response_class=UnicodeJSONResponse,
    lifespan=_lifespan,
)


@app.get("/")
def root():
    return {
        "name": config.SERVICE_NAME,
        "version": config.VERSION,
        "status": "ok",
        "features": {
            "proxy_pool": {
                "enabled": bool(config.PROXY_POOL_ENABLED),
                "auto_solve": bool(config.PROXY_POOL_AUTO),
                "precheck_before_use": bool(config.PROXY_POOL_PRECHECK),
                "rotate_max_per_request": config.PROXY_POOL_ROTATE_MAX,
                "target_size": config.PROXY_POOL_TARGET,
                "harvest_min_interval_s": config.PROXY_POOL_HARVEST_MIN_INTERVAL,
                "max_harvests_per_hour": config.PROXY_POOL_MAX_HARVESTS_PER_HOUR,
            },
            "vip_exits": {
                "configured": len(config.PROXY_VIP_LIST),
                "note": "ELMINYAWE_PROXY_VIP: your own permanent egress, tried first on every auto solve",
            },
            "fastpath": {
                "enabled": bool(config.FASTPATH_ENABLED),
                "timeout_s": config.FASTPATH_TIMEOUT,
                "note": "render-injection + precise-click schedule (5-25s), classic loop as fallback",
            },
            "browserless_v8": {
                "enabled": bool(config.V8_ENABLED),
                "timeout_s": config.V8_TIMEOUT,
                "note": "subprocess-isolated Turnstile V8 layer (default ON since v4.5.3; real-world 4/4 solves)",
            },
            "engine": {
                "default": config.ENGINE,
                "alternatives": ["patchright", "pydoll"],
            },
        },
        "endpoints": {
            "GET /": "service information (this page)",
            "GET /health": "health check (engine + workers + proxy-pool mode)",
            "GET /diagnose": "engine + connectivity diagnostics; add ?selftest=true for a live solve",
            "GET/POST /detect": "classify the page captcha (turnstile | recaptcha v2/v3/enterprise | hcaptcha) + sitekey - no solving",
            "GET /solve": "synchronous solve: url, optional sitekey, type (auto | turnstile | recaptcha_v2 | recaptcha_v3 | recaptcha_enterprise | hcaptcha), proxy, maxTimeout; no type = turnstile",
            "POST /v1": "synchronous solve with a JSON body: url, type?, sitekey?, action?, proxy?, headless?, useragent?, maxTimeout?, secret?, browser?",
            "GET/POST /task": "async solve - returns task_id (202) immediately; same parameters as /solve and /v1 (recommended for production)",
            "GET /result": "poll an async task with ?task_id=...",
            "GET /tasks": "list tracked async tasks",
            "GET/POST /recaptcha/v2": "solve reCAPTCHA v2 checkbox (audio path included)",
            "GET/POST /recaptcha/v3": "solve reCAPTCHA v3 score token (+ action)",
            "GET/POST /recaptcha/enterprise": "solve reCAPTCHA Enterprise score token (+ action)",
            "GET/POST /hcaptcha/solve": "solve an hCaptcha checkbox",
            "GET/POST /siteverify": "validate any token with ?token=... and ?secret=...",
            "GET/POST /clearance": "EXPERIMENTAL: navigate the real page, return cookies incl. cf_clearance + User-Agent",
            "GET /proxypool": "live smart free-proxy pool status (anti-burn lease engine)",
            "GET/POST /proxypool/refresh": "manual pool top-up now (paced: at most one per 60s)",
        },
        "solve_flow": (
            "v4.5.2 cascade: (1) YOUR VIP exit if ELMINYAWE_PROXY_VIP is set "
            "(round-robin, never evicted), (2) a verified free-proxy from the pool "
            "(rotate up to 4), (3) direct. Dead explicit proxies automatically fall "
            "back when ELMINYAWE_PROXY_FALLBACK=true."
        ),
    }


@app.get("/health")
def health():
    return {
        "status": "ok" if BROWSER_OK else "degraded",
        "browser": BROWSER_DETAIL,
        "engine_ready": BROWSER_OK,
        "max_concurrent": config.MAX_CONCURRENT,
        "listeners": [p for p in os.environ.get(config.LISTENERS_ENV, str(config.PRIMARY_PORT)).split(",") if p],
        "pool": pool.status(),
        "proxy_pool": {
            "enabled": bool(config.PROXY_POOL_ENABLED),
            "auto_solve": bool(config.PROXY_POOL_AUTO),
            "precheck": bool(config.PROXY_POOL_PRECHECK),
            "rotate_max": config.PROXY_POOL_ROTATE_MAX,
        },
        "version": config.VERSION,
    }


@app.get("/diagnose")
def diagnose(selftest: Optional[bool] = Query(False)):
    probe = diagnostics.connectivity_probe()
    v4_ok, v4_detail, v4_ms = probe["v4"]
    v6_ok, v6_detail, v6_ms = probe["v6"]

    body = {
        "status": "ok",
        "service": config.SERVICE_NAME,
        "version": config.VERSION,
        "engine": {
            "browser": BROWSER_DETAIL,
            "engine_ready": BROWSER_OK,
            "max_concurrent": config.MAX_CONCURRENT,
            "pool": pool.status(),
        },
        "fast_layers": {
            "fastpath": bool(config.FASTPATH_ENABLED),
            "v8": pool.v8_status(),
        },
        "connectivity": {
            "challenges_api_ipv4": {
                "reachable": v4_ok,
                "detail": v4_detail,
                "elapsed_ms": v4_ms,
            },
            "ipv6_challenge_egress": {
                "available": v6_ok,
                "probe_host": diagnostics.IPV6_PROBE_HOST,
                "detail": v6_detail,
                "elapsed_ms": v6_ms,
            },
        },
    }

    verdict_parts = []
    if BROWSER_OK:
        verdict_parts.append("engine ready (" + BROWSER_DETAIL + ")")
    else:
        verdict_parts.append("engine browser missing")
    if v4_ok and v6_ok:
        verdict_parts.append("dual-stack egress: all widget types supported")
    elif v4_ok:
        verdict_parts.append(
            "IPv4-only egress: widgets routed through IPv6-only challenge "
            "endpoints need an IPv6 proxy or Outbound IPv6 enabled"
        )
    else:
        verdict_parts.append("no path to the challenge infrastructure at all")
    body["connectivity"]["verdict"] = ". ".join(verdict_parts) + "."

    if selftest:
        selftest_block = orchestrator.selftest()
        body["engine"]["pool"] = pool.status()
        body = {"selftest": selftest_block, **body}
    return body


@app.get("/solve")
def solve_get(
    url: str = Query(...),
    type: Optional[str] = Query(None),
    sitekey: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    cdata: Optional[str] = Query(None),
    proxy: Optional[str] = Query(None),
    headless: Optional[bool] = Query(None),
    useragent: Optional[str] = Query(None),
    maxTimeout: Optional[int] = Query(None),
    secret: Optional[str] = Query(None),
    browser: Optional[str] = Query(None),
):
    body, code = orchestrator.handle_captcha(
        url, ctype=type, sitekey=sitekey, action=action, proxy=proxy,
        headless=headless, useragent=useragent, max_timeout=maxTimeout,
        secret=secret, browser=browser)
    return JSONResponse(status_code=code, content=body)


@app.post("/v1")
async def v1(request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    ctype = payload.get("type") or payload.get("captcha_type")
    if ctype:
        body, code = await run_in_threadpool(
            orchestrator.handle_captcha,
            payload.get("url") or payload.get("u"),
            ctype=ctype,
            sitekey=payload.get("sitekey") or payload.get("siteKey") or payload.get("site_key"),
            action=payload.get("action"),
            proxy=payload.get("proxy"),
            headless=payload.get("headless"),
            useragent=payload.get("useragent") or payload.get("user_agent"),
            max_timeout=payload.get("maxTimeout") or payload.get("max_timeout"),
            secret=payload.get("secret") or payload.get("siteverify_secret"),
            browser=payload.get("browser") or payload.get("browser_type"),
        )
    else:
        body, code = await run_in_threadpool(
            orchestrator.handle,
            payload.get("url") or payload.get("u"),
            sitekey=payload.get("sitekey") or payload.get("siteKey") or payload.get("site_key"),
            action=payload.get("action"),
            cdata=payload.get("cdata"),
            proxy=payload.get("proxy"),
            headless=payload.get("headless"),
            useragent=payload.get("useragent") or payload.get("user_agent"),
            max_timeout=payload.get("maxTimeout") or payload.get("max_timeout"),
            secret=payload.get("secret") or payload.get("siteverify_secret"),
            browser=payload.get("browser") or payload.get("browser_type"),
        )
    return JSONResponse(status_code=code, content=body)


def _captcha_query_kwargs(url, sitekey, action, proxy, headless, useragent,
                          maxTimeout, secret, browser):
    return {
        "url": url,
        "sitekey": sitekey,
        "action": action,
        "proxy": proxy,
        "headless": headless,
        "useragent": useragent,
        "max_timeout": maxTimeout,
        "secret": secret,
        "browser": browser,
    }


@app.get("/detect")
def detect_get(url: str = Query(...)):
    body, code = orchestrator.handle_detect(url)
    return JSONResponse(status_code=code, content=body)


@app.post("/detect")
async def detect_post(request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    body, code = await run_in_threadpool(
        orchestrator.handle_detect, payload.get("url") or payload.get("u"))
    return JSONResponse(status_code=code, content=body)


@app.get("/recaptcha/v2")
def recaptcha_v2_get(
    url: str = Query(...),
    sitekey: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    proxy: Optional[str] = Query(None),
    headless: Optional[bool] = Query(None),
    useragent: Optional[str] = Query(None),
    maxTimeout: Optional[int] = Query(None),
    secret: Optional[str] = Query(None),
    browser: Optional[str] = Query(None),
):
    body, code = orchestrator.handle_recaptcha_v2(
        **_captcha_query_kwargs(url, sitekey, action, proxy, headless,
                                useragent, maxTimeout, secret, browser))
    return JSONResponse(status_code=code, content=body)


@app.post("/recaptcha/v2")
async def recaptcha_v2_post(request: Request):
    payload = await _json_or_empty(request)
    body, code = await run_in_threadpool(orchestrator.handle_recaptcha_v2, **payload)
    return JSONResponse(status_code=code, content=body)


@app.get("/recaptcha/v3")
def recaptcha_v3_get(
    url: str = Query(...),
    sitekey: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    proxy: Optional[str] = Query(None),
    headless: Optional[bool] = Query(None),
    useragent: Optional[str] = Query(None),
    maxTimeout: Optional[int] = Query(None),
    secret: Optional[str] = Query(None),
    browser: Optional[str] = Query(None),
):
    body, code = orchestrator.handle_recaptcha_v3(
        **_captcha_query_kwargs(url, sitekey, action, proxy, headless,
                                useragent, maxTimeout, secret, browser))
    return JSONResponse(status_code=code, content=body)


@app.post("/recaptcha/v3")
async def recaptcha_v3_post(request: Request):
    payload = await _json_or_empty(request)
    body, code = await run_in_threadpool(orchestrator.handle_recaptcha_v3, **payload)
    return JSONResponse(status_code=code, content=body)


@app.get("/recaptcha/enterprise")
def recaptcha_enterprise_get(
    url: str = Query(...),
    sitekey: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    proxy: Optional[str] = Query(None),
    headless: Optional[bool] = Query(None),
    useragent: Optional[str] = Query(None),
    maxTimeout: Optional[int] = Query(None),
    secret: Optional[str] = Query(None),
    browser: Optional[str] = Query(None),
):
    body, code = orchestrator.handle_recaptcha_enterprise(
        **_captcha_query_kwargs(url, sitekey, action, proxy, headless,
                                useragent, maxTimeout, secret, browser))
    return JSONResponse(status_code=code, content=body)


@app.post("/recaptcha/enterprise")
async def recaptcha_enterprise_post(request: Request):
    payload = await _json_or_empty(request)
    body, code = await run_in_threadpool(orchestrator.handle_recaptcha_enterprise, **payload)
    return JSONResponse(status_code=code, content=body)


@app.get("/hcaptcha/solve")
def hcaptcha_get(
    url: str = Query(...),
    sitekey: Optional[str] = Query(None),
    proxy: Optional[str] = Query(None),
    headless: Optional[bool] = Query(None),
    useragent: Optional[str] = Query(None),
    maxTimeout: Optional[int] = Query(None),
    secret: Optional[str] = Query(None),
    browser: Optional[str] = Query(None),
):
    body, code = orchestrator.handle_hcaptcha(
        **_captcha_query_kwargs(url, sitekey, None, proxy, headless,
                                useragent, maxTimeout, secret, browser))
    return JSONResponse(status_code=code, content=body)


@app.post("/hcaptcha/solve")
async def hcaptcha_post(request: Request):
    payload = await _json_or_empty(request)
    body, code = await run_in_threadpool(orchestrator.handle_hcaptcha, **payload)
    return JSONResponse(status_code=code, content=body)


async def _json_or_empty(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    url = payload.get("url") or payload.get("u")
    if not url:
        return {"url": None}
    return {
        "url": url,
        "sitekey": payload.get("sitekey") or payload.get("siteKey") or payload.get("site_key"),
        "action": payload.get("action"),
        "proxy": payload.get("proxy"),
        "headless": payload.get("headless"),
        "useragent": payload.get("useragent") or payload.get("user_agent"),
        "max_timeout": payload.get("maxTimeout") or payload.get("max_timeout"),
        "secret": payload.get("secret") or payload.get("siteverify_secret"),
        "browser": payload.get("browser") or payload.get("browser_type"),
    }


@app.get("/clearance")
def clearance_get(
    url: str = Query(...),
    wait: Optional[int] = Query(None),
    proxy: Optional[str] = Query(None),
    headless: Optional[bool] = Query(None),
    useragent: Optional[str] = Query(None),
    browser: Optional[str] = Query(None),
):
    body, code = orchestrator.handle_clearance(url, wait=wait, proxy=proxy,
                                               headless=headless,
                                               useragent=useragent,
                                               browser=browser)
    return JSONResponse(status_code=code, content=body)


@app.post("/clearance")
async def clearance_post(request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    body, code = await run_in_threadpool(
        orchestrator.handle_clearance,
        payload.get("url") or payload.get("u"),
        wait=payload.get("wait") or payload.get("maxTimeout") or payload.get("max_timeout"),
        proxy=payload.get("proxy"),
        headless=payload.get("headless"),
        useragent=payload.get("useragent") or payload.get("user_agent"),
        browser=payload.get("browser") or payload.get("browser_type"),
    )
    return JSONResponse(status_code=code, content=body)


@app.get("/task")
def task_get(
    url: str = Query(...),
    sitekey: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    cdata: Optional[str] = Query(None),
    proxy: Optional[str] = Query(None),
    headless: Optional[bool] = Query(None),
    useragent: Optional[str] = Query(None),
    maxTimeout: Optional[int] = Query(None),
    secret: Optional[str] = Query(None),
    browser: Optional[str] = Query(None),
):
    payload = {"url": url, "sitekey": sitekey, "action": action,
               "cdata": cdata, "proxy": proxy, "headless": headless,
               "useragent": useragent, "maxTimeout": maxTimeout,
               "secret": secret, "browser": browser}
    body, code = tasks.create_task(payload)
    return JSONResponse(status_code=code, content=body)


@app.post("/task")
async def task_post(request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    body, code = tasks.create_task(payload)
    return JSONResponse(status_code=code, content=body)


@app.get("/result")
def result_get(task_id: str = Query(...)):
    body, code = tasks.task_view(str(task_id).strip())
    return JSONResponse(status_code=code, content=body)


@app.get("/tasks")
def tasks_list():
    return tasks.list_tasks()


@app.get("/siteverify")
def siteverify_get(
    token: str = Query(...),
    secret: str = Query(...),
):
    body, code = orchestrator.verify_handle(token, secret)
    return JSONResponse(status_code=code, content=body)


@app.get("/proxypool")
def proxypool_status():
    body = proxy_pool_status()
    body["auto_solve"] = bool(config.PROXY_POOL_AUTO)
    body["precheck"] = bool(config.PROXY_POOL_PRECHECK)
    body["rotate_max"] = config.PROXY_POOL_ROTATE_MAX
    return JSONResponse(status_code=200, content=body)


@app.post("/proxypool/refresh")
async def proxypool_refresh(max_probe: int = Query(64)):
    body = await run_in_threadpool(proxy_pool_refresh, max(8, min(300, max_probe)))
    return JSONResponse(status_code=200, content=body)


@app.get("/proxypool/refresh")
def proxypool_refresh_get(max_probe: int = Query(64)):
    body = proxy_pool_refresh(max(8, min(300, max_probe)))
    return JSONResponse(status_code=200, content=body)


@app.post("/siteverify")
async def siteverify_post(request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    body, code = await run_in_threadpool(
        orchestrator.verify_handle,
        payload.get("token") or payload.get("response"),
        payload.get("secret"),
    )
    return JSONResponse(status_code=code, content=body)


@app.exception_handler(StarletteHTTPException)
async def _http_error(request, exc):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "status": "error",
            "message": orchestrator.rebrand(str(exc.detail)),
            "version": config.VERSION,
        },
    )


@app.exception_handler(RequestValidationError)
async def _validation_error(request, exc):
    return JSONResponse(
        status_code=400,
        content={
            "status": "error",
            "message": "Invalid request parameters: a valid 'url' is required",
            "version": config.VERSION,
        },
    )


log.info("%s v%s ready | browser: %s | max_concurrent=%d",
         config.SERVICE_NAME, config.VERSION, BROWSER_DETAIL,
         config.MAX_CONCURRENT)
