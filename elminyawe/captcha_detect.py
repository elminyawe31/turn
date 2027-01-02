# ============================================================
#  ELMINYAWE multi-captcha detection (v4.0.0)
#  Pure HTML classification: which captcha provider does the page
#  use, which widget kind, and what sitekey/action it carries.
#  Detection priority: turnstile > hcaptcha > recaptcha.
# ============================================================
from __future__ import annotations

import re

# --- provider markers ------------------------------------------
RE_TURNSTILE_MARK = re.compile(
    r"""challenges\.cloudflare\.com/turnstile|cf-turnstile-response|["']cf-turnstile["']|class=["'][^"']*cf-turnstile""",
    re.I,
)
RE_HCAPTCHA_MARK = re.compile(
    r"""js\.hcaptcha\.com|h-captcha-response|class=["'][^"']*h-captcha|hcaptcha\.com/1/api\.js""",
    re.I,
)
RE_RECAPTCHA_MARK = re.compile(
    r"""google\.com/recaptcha|recaptcha\.net/recaptcha|g-recaptcha-response|class=["'][^"']*g-recaptcha|grecaptcha""",
    re.I,
)
RE_RECAPTCHA_ENTERPRISE_MARK = re.compile(
    r"""recaptcha/(enterprise|advanced)\.js|grecaptcha\.enterprise""",
    re.I,
)
RE_RECAPTCHA_V3_MARK = re.compile(
    r"""api\.js\?render=|grecaptcha\.execute|data-size=["']invisible["']""",
    re.I,
)

# --- sitekey / action extraction -------------------------------
RE_DATA_SITEKEY = re.compile(
    r"""data-sitekey\s*=\s*["']([0-9A-Za-z_\-]{20,60})["']""", re.I
)
RE_RENDER_SITEKEY = re.compile(r"""render=([0-9A-Za-z_\-]{30,60})""", re.I)
RE_JSON_SITEKEY = re.compile(r""""sitekey"\s*:\s*"([0-9A-Za-z_\-]{20,60})""", re.I)
RE_ACTION = re.compile(r"""data-action\s*=\s*["']([^"']{1,120})["']""", re.I)
RE_V3_ACTION = re.compile(r"""execute\s*\(\s*['"][0-9A-Za-z_\-]{20,60}['"]\s*,\s*\{\s*action\s*:\s*['"]([^'"]{1,120})['"]""", re.I)


def _sitekey_from(html: str) -> tuple:
    m = RE_DATA_SITEKEY.search(html)
    if m:
        return m.group(1), "auto_detected:data-sitekey"
    m = RE_RENDER_SITEKEY.search(html)
    if m:
        return m.group(1), "auto_detected:render-param"
    m = RE_JSON_SITEKEY.search(html)
    if m:
        return m.group(1), "auto_detected:embedded"
    return None, None


def detect_captcha(html: str) -> dict:
    """Classify the captcha provider used by an HTML string.
    Returns {provider, recaptcha_kind, sitekey, sitekey_source, action}."""
    out = {
        "provider": "none",
        "recaptcha_kind": None,
        "sitekey": None,
        "sitekey_source": None,
        "action": None,
    }
    if not html:
        return out

    if RE_TURNSTILE_MARK.search(html):
        out["provider"] = "turnstile"
        key, source = _sitekey_from(html)
        out["sitekey"], out["sitekey_source"] = key, source
        m = RE_ACTION.search(html)
        if m:
            out["action"] = m.group(1)
        return out

    if RE_HCAPTCHA_MARK.search(html):
        out["provider"] = "hcaptcha"
        key, source = _sitekey_from(html)
        out["sitekey"], out["sitekey_source"] = key, source
        return out

    if RE_RECAPTCHA_MARK.search(html):
        out["provider"] = "recaptcha"
        if RE_RECAPTCHA_ENTERPRISE_MARK.search(html):
            out["recaptcha_kind"] = "enterprise"
        elif RE_RECAPTCHA_V3_MARK.search(html):
            out["recaptcha_kind"] = "v3"
        else:
            out["recaptcha_kind"] = "v2"
        key, source = _sitekey_from(html)
        out["sitekey"], out["sitekey_source"] = key, source
        m = RE_ACTION.search(html)
        if m:
            out["action"] = m.group(1)
        else:
            m = RE_V3_ACTION.search(html)
            if m:
                out["action"] = m.group(1)
        return out

    return out


# Official TEST sitekeys (documented by each provider for integration
# testing). Tokens produced against them only verify with the paired
# TEST secrets - used purely to label results honestly.
OFFICIAL_TEST_SITEKEYS = {
    "turnstile": "1x00000000000000000000AA",
    "recaptcha": "6LeIxAcTAAAAAJcZVRqyHh71UMIEGNQ_MXjiZKhI",
    "hcaptcha": "10000000-ffff-ffff-ffff-000000000001",
}
