# ============================================================
#  ELMINYAWE orchestration layer (v4.0.0)
#  Shared handler for GET /solve + POST /v1 (+ /task workers and
#  /diagnose selftest) and the experimental clearance handler.
#  Byte-compatible with the v3.x _handle() behavior:
#    same validation, same sitekey auto-detection, same
#    maxTimeout->attempts mapping, same 503-Busy slot semantics,
#    same status mapping (failure->504, error->502, busy->503).
# ============================================================
from __future__ import annotations

import json
import logging
import re
import time
from typing import Optional

from . import captcha_detect, config, detect, diagnostics, pool
from .responses import DUMMY_TOKEN, error_body as _error_body, ok_body, rebrand
from .siteverify import siteverify as _siteverify, verify_token as _verify_token
from .util import now_ms

log = logging.getLogger("elminyawe.api")


def _validate_browser(browser, started):
    """Returns (browser, error_body). error_body is None when valid."""
    if browser is None:
        return None, None
    browser = str(browser).strip().lower() or None
    if browser and browser not in config.ALLOWED_BROWSERS:
        return None, _error_body(
            f"Unsupported browser '{browser}'; "
            f"supported: {', '.join(config.ALLOWED_BROWSERS)}",
            started, "InvalidInput")
    return browser, None


def _normalize_proxy(proxy):
    if isinstance(proxy, dict):
        proxy = proxy.get("url") or proxy.get("server") or None
    if proxy is not None:
        proxy = str(proxy).strip() or None
    return proxy


def _attempts_for(max_timeout):
    if not max_timeout:
        return None
    try:
        return max(3, min(int(round(int(max_timeout) / 2500)), 40))
    except Exception:
        return None


def _wait_result(engine_result, started, url, sitekey, sitekey_source,
                 widget, action, cdata, proxy, headless, display_ua,
                 secret, browser):
    token = (engine_result.turnstile_value or "").strip()
    if engine_result.status == "success" and token and len(token) >= 20:
        log.info("solved in %ss (token=%s...)",
                 engine_result.elapsed_time_seconds, token[:12])
        verify_block = None
        if secret:
            log.info("validating the token through Cloudflare siteverify")
            verify_block = _siteverify(token, str(secret).strip())
        body = ok_body(url=url, sitekey=sitekey,
                       sitekey_source=sitekey_source, token=token,
                       widget=widget, action=action, cdata=cdata,
                       proxy=proxy, headless=headless,
                       useragent=display_ua, started=started,
                       engine_result=engine_result,
                       siteverify=verify_block, browser=browser)
        return body, 200

    if engine_result.status == "busy":
        return (_error_body(
            "Solver busy: all worker slots are in use, retry shortly",
            started, "Busy"), 503)
    if engine_result.status == "failure":
        code, err_type = 504, "SolveTimeout"
    elif engine_result.status == "error":
        code, err_type = 502, "EngineError"
    else:
        code, err_type = 502, "InvalidToken"
    message = engine_result.reason or "the engine returned an empty or invalid token"
    detail = (f"token={token!r}" if err_type == "InvalidToken" else message)
    return (_error_body(f"Could not solve the challenge: {message}",
                        started, err_type, detail=detail,
                        extra={"hints": diagnostics.failure_hints()}), code)


def handle(url, sitekey=None, action=None, cdata=None, proxy=None,
           headless=None, useragent=None, max_timeout=None, secret=None,
           browser=None, worker_wait=None, attempts=None) -> tuple:
    """Solve one Turnstile challenge through the pooled engine.
    `attempts` (async /task path) overrides the max_timeout-derived default."""
    started = now_ms()
    try:
        if not url or not re.match(r"^https?://", str(url).strip(), re.I):
            return (_error_body(
                "A valid 'url' (http/https) is required",
                started, "InvalidInput"), 400)
        url = str(url).strip()

        browser, err = _validate_browser(browser, started)
        if err is not None:
            return err, 400

        proxy = _normalize_proxy(proxy)

        sitekey_source = "provided"
        widget = {}
        if sitekey:
            sitekey = str(sitekey).strip()
        else:
            log.info("sitekey not provided -> smart inspection: %s", url)
            info = detect.inspect_page(url)
            widget = dict(info.get("widget") or {})
            if info.get("sitekey"):
                sitekey = info["sitekey"]
                sitekey_source = info.get("sitekey_source") or "auto_detected"
                log.info("auto-detected sitekey: %s...", sitekey[:12])
            else:
                reason = (
                    "target page could not be fetched"
                    if not info.get("page_fetched")
                    else "no Turnstile widget found on the page"
                )
                extra = {
                    "url": url,
                    "inspection": {
                        k: v for k, v in info.items() if k != "sitekey"
                    },
                }
                return (_error_body(
                    "Sitekey is required and auto-detection failed: "
                    f"{reason}. Pass 'sitekey' explicitly.",
                    started, "SitekeyNotFound", extra=extra), 422)

        if not action and widget.get("action"):
            action = widget.get("action")
        if not cdata and widget.get("cdata"):
            cdata = widget.get("cdata")

        # client-supplied attempts (async /task path) wins; otherwise derive
        # from max_timeout exactly as the sync endpoints always did.
        try:
            _cli_attempts = max(1, int(attempts)) if attempts else None
        except (TypeError, ValueError):
            _cli_attempts = None
        attempts = _cli_attempts or _attempts_for(max_timeout)

        #  v3.3.0 UA policy: only an explicit UA (param / ELMINYAWE_UA) is
        #  forced; otherwise the engine uses the real browser UA (headed)
        #  or a version-matched auto UA (headless). Never mix them.
        explicit_ua = useragent or config.ELMINYAWE_UA or None
        display_ua = explicit_ua or "auto (real browser UA)"
        headless = config.HEADLESS_DEFAULT if headless is None else bool(headless)

        params = {
            "kind": "solve",
            "url": url,
            "sitekey": sitekey,
            "action": action,
            "cdata": cdata,
            "proxy": proxy,
            "headless": headless,
            "useragent": explicit_ua,
            "attempts": attempts,
            "channel": browser or config.BROWSER_DEFAULT,
        }
        wait = config.WORKER_WAIT if worker_wait is None else worker_wait

        log.info("solving: %s | sitekey=%s... | action=%s | proxy=%s | browser=%s",
                 url, (sitekey or "?")[:12], action or "-", bool(proxy),
                 browser or config.BROWSER_DEFAULT)
        job = pool.submit(params, wait)
        finished = job.done.wait(wait + config.SOLVE_HARD_LIMIT)
        engine_result = job.result
        if not finished or engine_result is None:
            job.cancelled = True
            engine_result = type("R", (), {
                "turnstile_value": None,
                "elapsed_time_seconds": round((now_ms() - started) / 1000, 3),
                "status": "error",
                "reason": "solver did not finish within the hard limit",
            })()

        return _wait_result(engine_result, started, url, sitekey,
                            sitekey_source, widget, action, cdata, proxy,
                            headless, display_ua, secret,
                            browser)

    except Exception as exc:
        log.exception("unexpected error")
        return (_error_body(
            f"Unexpected internal error: {type(exc).__name__}: {exc}",
            started, "InternalError"), 500)


def handle_clearance(url, wait=None, proxy=None, headless=None,
                     useragent=None, browser=None, worker_wait=None) -> tuple:
    """EXPERIMENTAL: navigate the real page, wait for cf_clearance,
    return cookies + UA (+ any Turnstile token produced on the way)."""
    started = now_ms()
    try:
        if not url or not re.match(r"^https?://", str(url).strip(), re.I):
            return (_error_body(
                "A valid 'url' (http/https) is required",
                started, "InvalidInput"), 400)
        url = str(url).strip()

        browser, err = _validate_browser(browser, started)
        if err is not None:
            return err, 400

        proxy = _normalize_proxy(proxy)
        if wait is not None:
            try:
                wait = max(5, min(int(wait), 180))
            except Exception:
                wait = None

        explicit_ua = useragent or config.ELMINYAWE_UA or None
        headless = config.HEADLESS_DEFAULT if headless is None else bool(headless)

        params = {
            "kind": "clearance",
            "url": url,
            "wait": wait or config.CLEARANCE_WAIT_DEFAULT,
            "proxy": proxy,
            "headless": headless,
            "useragent": explicit_ua,
            "channel": browser or config.BROWSER_DEFAULT,
        }
        wait_slot = config.WORKER_WAIT if worker_wait is None else worker_wait
        log.info("clearance: %s | proxy=%s | browser=%s",
                 url, bool(proxy), browser or config.BROWSER_DEFAULT)
        job = pool.submit(params, wait_slot)
        finished = job.done.wait(wait_slot + max(60, (wait or config.CLEARANCE_WAIT_DEFAULT)) + 60)
        outcome = job.result
        if not finished or outcome is None:
            job.cancelled = True
            return (_error_body(
                "Clearance solve did not finish in time, retry",
                started, "SolveTimeout"), 504)

        if outcome.status == "busy":
            return (_error_body(
                "Solver busy: all worker slots are in use, retry shortly",
                started, "Busy"), 503)
        if outcome.status == "error":
            return (_error_body(
                f"Could not obtain clearance: {outcome.reason}",
                started, "EngineError"), 502)
        if outcome.status != "success":
            return (_error_body(
                f"Could not obtain clearance: {outcome.reason}",
                started, "SolveTimeout",
                extra={
                    "url": url,
                    "http_status": outcome.http_status,
                    "hints": diagnostics.failure_hints(),
                }), 504)

        ended = now_ms()
        body = {
            "status": "ok",
            "message": ("Clearance obtained!"
                        if (outcome.cf_clearance or outcome.token)
                        else "No challenge detected on the page"),
            "start_timestamp": started,
            "end_timestamp": ended,
            "version": config.VERSION,
            "result": {
                "url": url,
                "mode": "clearance (experimental)",
                "cf_clearance": outcome.cf_clearance,
                "token": outcome.token,
                "cookies": outcome.cookies,
                "user_agent": outcome.user_agent,
                "http_status": outcome.http_status,
                "proxy": proxy or None,
                "browser_type": browser or config.BROWSER_DEFAULT,
                "headless": bool(headless),
                "challenge_note": outcome.reason,
                "timing": {
                    "solve_seconds": outcome.elapsed,
                    "total_ms": ended - started,
                },
                "note": (
                    "Replay requests with the SAME user_agent returned here "
                    "and, if a proxy was used, the SAME proxy. cf_clearance "
                    "is IP-bound; Turnstile tokens are single-use."
                ),
            },
            "solution": {
                "cf_clearance": outcome.cf_clearance,
                "user_agent": outcome.user_agent,
                "cookies": outcome.cookies,
                "token": outcome.token,
                "url": url,
            },
        }
        return body, 200

    except Exception as exc:
        log.exception("unexpected clearance error")
        return (_error_body(
            f"Unexpected internal error: {type(exc).__name__}: {exc}",
            started, "InternalError"), 500)


def verify_handle(token, secret) -> tuple:
    """Standalone token validation through Cloudflare siteverify."""
    started = now_ms()
    if not token or not str(token).strip():
        return (_error_body("A 'token' is required to verify",
                            started, "InvalidInput"), 400)
    if not secret or not str(secret).strip():
        return (_error_body(
            "A 'secret' is required (the Turnstile secret key paired with the sitekey)",
            started, "InvalidInput"), 400)
    token = str(token).strip()
    verdict = _siteverify(token, str(secret).strip())
    if verdict.get("success") is None:
        return (_error_body(
            "Could not reach Cloudflare siteverify, try again",
            started, "SiteverifyUnreachable", detail=verdict.get("error"),
            extra={"token": token}), 502)
    accepted = bool(verdict.get("success"))
    body = {
        "status": "ok" if accepted else "error",
        "message": ("Token accepted by Cloudflare siteverify" if accepted
                    else "Token rejected by Cloudflare siteverify"),
        "start_timestamp": started,
        "end_timestamp": now_ms(),
        "version": config.VERSION,
        "result": {
            "token": token,
            "siteverify": verdict,
        },
    }
    if token.upper() == DUMMY_TOKEN:
        body["result"]["token_type"] = "cloudflare_dummy_token"
    return body, 200


def selftest() -> dict:
    """Live engine self-test with Cloudflare's official TEST sitekey."""
    t0 = now_ms()
    params = {
        "kind": "solve",
        "url": "https://" + diagnostics.IPV4_PROBE_HOST,
        "sitekey": "1x00000000000000000000AA",
        "attempts": 6,
        "headless": config.HEADLESS_DEFAULT,
        "channel": config.BROWSER_DEFAULT,
    }
    job = pool.submit(params, config.WORKER_WAIT)
    job.done.wait(config.WORKER_WAIT + 120)
    res = job.result
    if res is None:
        tok, status, reason = None, "error", "no result (pool busy?)"
    else:
        tok = res.turnstile_value
        status, reason = res.status, res.reason
    return {
        "token": tok or None,
        "token_type": ("cloudflare_dummy_token" if tok == DUMMY_TOKEN else None),
        "engine_status": status,
        "reason": reason,
        "elapsed_ms": now_ms() - t0,
    }


# ==================================================================
#  v4.0.0: multi-captcha orchestration (recaptcha v2/v3/enterprise,
#  hcaptcha, auto-detection). Same envelope philosophy: token first.
# ==================================================================

def _normalize_type(ctype, started):
    if ctype is None:
        return None, None
    ctype = str(ctype).strip().lower() or None
    if ctype and ctype not in config.CAPTCHA_TYPES:
        return (None, _error_body(
            f"Unsupported captcha type '{ctype}'; supported: "
            f"{', '.join(config.CAPTCHA_TYPES)}",
            started, "InvalidInput"))
    return ctype, None


def _detect_or_error(url, started, prefer=None):
    """Fetch the page and classify the captcha. Returns (info, error)."""
    try:
        code, html = detect.fetch_page(url)
    except Exception as exc:
        return None, _error_body(
            f"Could not fetch the target page for detection: "
            f"{type(exc).__name__}: {exc}",
            started, "DetectFailed")
    info = captcha_detect.detect_captcha(html)
    info["http_status"] = code
    if prefer:
        info["provider"] = prefer
    if info["provider"] == "none":
        return None, _error_body(
            "No captcha provider detected on the target page",
            started, "NoCaptchaDetected", extra={"url": url})
    if not info.get("sitekey"):
        return None, _error_body(
            f"A '{info['provider']}' widget was detected but no sitekey was "
            f"found on the page. Pass 'sitekey' explicitly.",
            started, "SitekeyNotFound", extra={"url": url,
                                               "detection": info})
    return info, None


def _captcha_result_body(engine_result, started, provider, url, sitekey,
                         action, secret, browser, headless, proxy,
                         sitekey_source="provided"):
    token = (getattr(engine_result, "token", "") or "").strip()
    if engine_result.status == "success" and token and len(token) >= 10:
        verify_block = None
        if secret:
            verify_block = _verify_token(provider, token, str(secret).strip())
        ended = now_ms()
        result = {
            "token": token,
            "provider": provider,
            "url": url,
            "sitekey": sitekey,
            "sitekey_source": sitekey_source,
        }
        if provider.startswith("recaptcha"):
            result["action"] = action
        if verify_block is not None:
            result["siteverify"] = verify_block
        test_key = captcha_detect.OFFICIAL_TEST_SITEKEYS.get(
            "recaptcha" if provider.startswith("recaptcha") else provider)
        if test_key and sitekey == test_key:
            result["token_type"] = "provider_dummy_token"
            result["note"] = (
                "The official TEST sitekey was used, so this token proves "
                "the whole solving pipeline works but only verifies against "
                "that provider's paired TEST secret - not in production."
            )
        elif token.upper() == DUMMY_TOKEN:
            result["token_type"] = "cloudflare_dummy_token"
        result.update({
            "proxy": proxy or None,
            "browser_type": browser or config.BROWSER_DEFAULT,
            "headless": bool(headless),
            "timing": {
                "solve_seconds": engine_result.elapsed_time_seconds,
                "total_ms": ended - started,
            },
        })
        return {
            "status": "ok",
            "message": "Challenge solved!",
            "start_timestamp": started,
            "end_timestamp": ended,
            "version": config.VERSION,
            "result": result,
            "solution": {
                "token": token,
                "provider": provider,
                "url": url,
                "sitekey": sitekey,
                **({"action": action} if provider.startswith("recaptcha") else {}),
            },
        }, 200

    if engine_result.status == "busy":
        return (_error_body(
            "Solver busy: all worker slots are in use, retry shortly",
            started, "Busy"), 503)
    if engine_result.status == "failure":
        code, err_type = 504, "SolveTimeout"
    elif engine_result.status == "error":
        code, err_type = 502, "EngineError"
    else:
        code, err_type = 502, "InvalidToken"
    message = engine_result.reason or "the engine returned an empty token"
    return (_error_body(f"Could not solve the challenge: {message}",
                        started, err_type,
                        extra={"provider": provider,
                               "hints": diagnostics.failure_hints(provider)}),
            code)


def _run_captcha(kind, started, url, sitekey=None, action=None, proxy=None,
                 headless=None, useragent=None, max_timeout=None, secret=None,
                 browser=None, worker_wait=None, sitekey_required=True,
                 sitekey_source=None):
    """Shared flow: optional detection -> pool submit -> envelope."""
    try:
        if not url or not re.match(r"^https?://", str(url).strip(), re.I):
            return (_error_body(
                "A valid 'url' (http/https) is required",
                started, "InvalidInput"), 400)
        url = str(url).strip()

        browser, err = _validate_browser(browser, started)
        if err is not None:
            return err, 400
        proxy = _normalize_proxy(proxy)

        if sitekey_source is None:
            sitekey_source = "provided"
        if sitekey:
            sitekey = str(sitekey).strip()
        elif sitekey_required:
            log.info("sitekey not provided -> smart inspection: %s", url)
            info, err = _detect_or_error(url, started)
            if err is not None:
                err_type = (err.get("error") or {}).get("type")
                return err, 422 if err_type == "SitekeyNotFound" else 424
            sitekey = info["sitekey"]
            sitekey_source = info.get("sitekey_source") or "auto_detected"
            if not action and info.get("action"):
                action = info.get("action")

        attempts = _attempts_for(max_timeout)
        explicit_ua = useragent or config.ELMINYAWE_UA or None
        headless = config.HEADLESS_DEFAULT if headless is None else bool(headless)

        params = {
            "kind": kind,
            "url": url,
            "sitekey": sitekey,
            "action": action,
            "proxy": proxy,
            "headless": headless,
            "useragent": explicit_ua,
            "attempts": attempts,
            "channel": browser or config.BROWSER_DEFAULT,
        }
        wait = config.WORKER_WAIT if worker_wait is None else worker_wait
        log.info("solving [%s]: %s | sitekey=%s... | browser=%s",
                 kind, url, (sitekey or "?")[:12], browser or config.BROWSER_DEFAULT)
        job = pool.submit(params, wait)
        finished = job.done.wait(wait + config.SOLVE_HARD_LIMIT)
        engine_result = job.result
        if not finished or engine_result is None:
            job.cancelled = True
            return (_error_body(
                "Solver did not finish within the hard limit, retry",
                started, "SolveTimeout"), 504)
        return _captcha_result_body(
            engine_result, started, kind, url, sitekey, action, secret,
            browser, headless, proxy, sitekey_source)
    except Exception as exc:
        log.exception("unexpected error")
        return (_error_body(
            f"Unexpected internal error: {type(exc).__name__}: {exc}",
            started, "InternalError"), 500)


def handle_detect(url, worker_wait=None) -> tuple:
    """Classify which captcha the target page uses (no solving)."""
    started = now_ms()
    try:
        if not url or not re.match(r"^https?://", str(url).strip(), re.I):
            return (_error_body(
                "A valid 'url' (http/https) is required",
                started, "InvalidInput"), 400)
        info, err = _detect_or_error(str(url).strip(), started)
        if err is not None:
            return err, 424
        return {
            "status": "ok",
            "message": "Detection complete",
            "start_timestamp": started,
            "end_timestamp": now_ms(),
            "version": config.VERSION,
            "result": info,
        }, 200
    except Exception as exc:
        return (_error_body(
            f"Unexpected internal error: {type(exc).__name__}: {exc}",
            started, "InternalError"), 500)


def handle_captcha(url, ctype=None, sitekey=None, action=None, cdata=None,
                   proxy=None, headless=None, useragent=None, max_timeout=None,
                   secret=None, browser=None, worker_wait=None,
                   attempts=None) -> tuple:
    """Auto / explicit-type multi-captcha handler (used by /solve and /v1
    when 'type' is given). `attempts` is honored for turnstile; other
    providers keep their max_timeout-derived retry budget."""
    started = now_ms()
    ctype, err = _normalize_type(ctype, started)
    if err is not None:
        return err, 400

    if ctype is None or ctype == "turnstile":
        #  legacy behavior: turnstile solve (byte-compatible with v3.x)
        return handle(url, sitekey=sitekey, action=action, cdata=cdata,
                      proxy=proxy, headless=headless, useragent=useragent,
                      max_timeout=max_timeout, secret=secret, browser=browser,
                      worker_wait=worker_wait, attempts=attempts)

    if ctype == "auto":
        #  classify the page first, then dispatch to the right flow
        if not url or not re.match(r"^https?://", str(url).strip(), re.I):
            return (_error_body("A valid 'url' (http/https) is required",
                                started, "InvalidInput"), 400)
        info, err = _detect_or_error(str(url).strip(), started)
        if err is not None:
            return err, 424
        provider = info["provider"]
        if provider == "turnstile":
            return handle(url, sitekey=sitekey or info.get("sitekey"),
                          action=action or info.get("action"), cdata=None,
                          proxy=proxy, headless=headless,
                          useragent=useragent, max_timeout=max_timeout,
                          secret=secret, browser=browser,
                          worker_wait=worker_wait, attempts=attempts)
        kind = provider if provider == "hcaptcha" else (
            f"recaptcha_{info.get('recaptcha_kind') or 'v2'}")
        return _run_captcha(
            kind, started, url,
            sitekey=sitekey or info.get("sitekey"),
            action=action or info.get("action"),
            proxy=proxy, headless=headless, useragent=useragent,
            max_timeout=max_timeout, secret=secret, browser=browser,
            worker_wait=worker_wait,
            sitekey_source=info.get("sitekey_source") or "auto_detected")

    return _run_captcha(ctype, started, url, sitekey=sitekey, action=action,
                        proxy=proxy, headless=headless, useragent=useragent,
                        max_timeout=max_timeout, secret=secret, browser=browser,
                        worker_wait=worker_wait)


def handle_recaptcha_v2(url, sitekey=None, action=None, proxy=None,
                        headless=None, useragent=None, max_timeout=None,
                        secret=None, browser=None, worker_wait=None) -> tuple:
    return _run_captcha("recaptcha_v2", now_ms(), url, sitekey=sitekey,
                        action=action, proxy=proxy, headless=headless,
                        useragent=useragent, max_timeout=max_timeout,
                        secret=secret, browser=browser, worker_wait=worker_wait)


def handle_recaptcha_v3(url, sitekey=None, action=None, proxy=None,
                        headless=None, useragent=None, max_timeout=None,
                        secret=None, browser=None, worker_wait=None) -> tuple:
    return _run_captcha("recaptcha_v3", now_ms(), url, sitekey=sitekey,
                        action=action, proxy=proxy, headless=headless,
                        useragent=useragent, max_timeout=max_timeout,
                        secret=secret, browser=browser, worker_wait=worker_wait)


def handle_recaptcha_enterprise(url, sitekey=None, action=None, proxy=None,
                                headless=None, useragent=None,
                                max_timeout=None, secret=None, browser=None,
                                worker_wait=None) -> tuple:
    return _run_captcha("recaptcha_enterprise", now_ms(), url,
                        sitekey=sitekey, action=action, proxy=proxy,
                        headless=headless, useragent=useragent,
                        max_timeout=max_timeout, secret=secret,
                        browser=browser, worker_wait=worker_wait)


def handle_hcaptcha(url, sitekey=None, action=None, proxy=None,
                    headless=None, useragent=None, max_timeout=None,
                    secret=None, browser=None, worker_wait=None) -> tuple:
    del action  # hCaptcha has no action concept - accepted for symmetry
    return _run_captcha("hcaptcha", now_ms(), url, sitekey=sitekey,
                        proxy=proxy, headless=headless, useragent=useragent,
                        max_timeout=max_timeout, secret=secret, browser=browser,
                        worker_wait=worker_wait)
