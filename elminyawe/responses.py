# ============================================================
#  ELMINYAWE response envelopes (v4.0.0)
#  Token-first envelope, byte-compatible with v3.x
#  (only "version" changes). Includes the white-label safety
#  filter that strips internal engine names from any message.
# ============================================================
from __future__ import annotations

from typing import Optional

from . import config
from .util import now_ms

# Cloudflare's documented behavior: Turnstile TEST sitekeys always return
# this exact dummy token (developers.cloudflare.com/turnstile/troubleshooting/testing)
DUMMY_TOKEN = "XXXX.DUMMY.TOKEN.XXXX"

# ------------------------------------------------------------------
#  White-label safety: strip internal engine names from any message
# ------------------------------------------------------------------
_LEAKS = (
    ("TurnstileAPIServer", "elminyawe-engine"),
    ("TurnstileSolver", "ElminyaweSolver"),
    ("turnstile_solver", "elminyawe-engine"),
    ("turnstile-solver", "elminyawe-engine"),
    ("elminyawe_engine", "engine"),
    ("elminyawe_pool", "engine"),
    ("patchright", "engine"),
    ("Patchright", "engine"),
    ("playwright", "engine"),
    ("Playwright", "engine"),
    ("camoufox", "engine"),
    ("sync_solver", "engine"),
)


def rebrand(text):
    if not isinstance(text, str):
        return text
    for leaked, branded in _LEAKS:
        text = text.replace(leaked, branded)
    return text


def ok_body(url, sitekey, sitekey_source, token, widget, action, cdata,
            proxy, headless, useragent, started, engine_result,
            siteverify=None, browser=None) -> dict:
    ended = now_ms()
    result = {
        "token": token,
        "cf_tokens": {"cf-turnstile-response": token},
    }
    if siteverify is not None:
        result["siteverify"] = siteverify
    result.update({
        "token": token,
        "provider": "turnstile",
        "url": url,
        "sitekey": sitekey,
        "sitekey_source": sitekey_source,
        "challenge_solved": True,
        "action": action,
        "cdata": cdata,
        "proxy": proxy or None,
        "user_agent": useragent,
        "browser_type": browser or config.BROWSER_DEFAULT,
        "headless": bool(headless),
        "widget": widget or {},
        "timing": {
            "solve_seconds": engine_result.elapsed_time_seconds,
            "total_ms": ended - started,
        },
    })
    if token.upper() == DUMMY_TOKEN:
        result["token_type"] = "cloudflare_dummy_token"
        result["note"] = (
            "This is Cloudflare's official DUMMY token: the target page uses a "
            "Turnstile TEST sitekey (e.g. 1x00000000000000000000AA). Cloudflare's "
            "documentation defines test sitekeys to always return "
            "'XXXX.DUMMY.TOKEN.XXXX', so this token proves the whole solving "
            "pipeline works. Dummy tokens are only accepted by Cloudflare TEST "
            "secret keys; real sitekeys produce production tokens that start "
            "with '0.' or '1.'"
        )
    elif token.startswith("0."):
        #  classic production token format - no note needed
        result["token_type"] = "production_token"
    elif token.startswith("1."):
        #  newer Cloudflare-issued production format observed on some widgets;
        #  the widget itself emits it into cf-turnstile-response after the
        #  challenge passes, so it is a genuine Cloudflare token. Final
        #  acceptance is proven server-side via siteverify (see /siteverify).
        result["token_type"] = "production_token"
        result["note"] = (
            "Token prefix '1.' is a newer Cloudflare-issued production "
            "format (emitted by the widget itself after the challenge "
            "passed). Confirm server-side acceptance via /siteverify "
            "with the site's secret key."
        )
    else:
        result["warning"] = (
            "token format looks unusual "
            "(Turnstile tokens normally start with '0.' or '1.')"
        )
    return {
        "status": "ok",
        "message": "Challenge solved!",
        "start_timestamp": started,
        "end_timestamp": ended,
        "version": config.VERSION,
        "result": result,
        "solution": {
            "token": token,
            "turnstile_response": token,
            "url": url,
            "sitekey": sitekey,
        },
    }


def error_body(message, started, err_type=None, detail=None, extra=None) -> dict:
    ended = now_ms()
    body = {
        "status": "error",
        "message": rebrand(message),
        "start_timestamp": started,
        "end_timestamp": ended,
        "version": config.VERSION,
    }
    if err_type:
        body["error"] = {
            "type": err_type,
            "detail": rebrand(detail) if detail else None,
        }
    if extra:
        body["result"] = extra
    return body
