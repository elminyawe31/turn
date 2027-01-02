# ============================================================
#  ELMINYAWE siteverify client (v4.0.0)
#  Server-side validation of any Turnstile token through
#  Cloudflare siteverify. Ported unchanged from v3.x.
# ============================================================
from __future__ import annotations

import json
import ssl
import time
import urllib.parse
import urllib.request

from . import config
from .util import now_ms

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
SITEVERIFY_MAX_BYTES = 1_000_000

#  v4.0.0: provider-specific verification endpoints
PROVIDER_VERIFY_URLS = {
    "turnstile": "https://challenges.cloudflare.com/turnstile/v0/siteverify",
    "recaptcha": "https://www.google.com/recaptcha/api/siteverify",
    "recaptcha_v2": "https://www.google.com/recaptcha/api/siteverify",
    "recaptcha_v3": "https://www.google.com/recaptcha/api/siteverify",
    "recaptcha_enterprise": "https://www.google.com/recaptcha/api/siteverify",
    "hcaptcha": "https://api.hcaptcha.com/siteverify",
}


def siteverify(token, secret) -> dict:
    """Validate a Turnstile token via Cloudflare siteverify (v3.x API)."""
    return verify_token("turnstile", token, secret)


def verify_token(provider: str, token, secret) -> dict:
    """Verify a token against the right provider endpoint.
    provider: turnstile | recaptcha_v2 | recaptcha_v3 | recaptcha_enterprise | hcaptcha"""
    url = PROVIDER_VERIFY_URLS.get(provider, SITEVERIFY_URL)
    t0 = now_ms()
    data = urllib.parse.urlencode({
        "secret": str(secret),
        "response": str(token),
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": config.REQUEST_UA,
            },
            method="POST",
        )
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(
            req, timeout=config.SITEVERIFY_TIMEOUT, context=ctx
        ) as resp:
            payload = json.loads(
                resp.read(SITEVERIFY_MAX_BYTES).decode("utf-8", "replace")
            )
        if not isinstance(payload, dict):
            raise ValueError("siteverify returned a non-object payload")
        out = {
            "endpoint": url,
            "success": bool(payload.get("success")),
            "challenge_ts": payload.get("challenge_ts"),
            "hostname": payload.get("hostname"),
            "error_codes": payload.get("error-codes") or [],
        }
        if "score" in payload:
            out["score"] = payload.get("score")
            out["score_reason"] = payload.get("score_reason") or payload.get("score-reason")
        if payload.get("messages"):
            out["messages"] = payload["messages"]
        if isinstance(payload.get("metadata"), dict):
            out["metadata"] = payload["metadata"]
        out["verified_in_ms"] = now_ms() - t0
        return out
    except Exception as exc:
        return {
            "endpoint": url,
            "success": None,
            "error": f"{type(exc).__name__}: {exc}",
            "verified_in_ms": now_ms() - t0,
        }
