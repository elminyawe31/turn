# ============================================================
#  ELMINYAWE hCaptcha engine (v4.0.0)
#  Local browser solving, no third-party services:
#  render a local widget page, click the checkbox, read the token
#  from the h-captcha-response field.
#
#  Honest limit: hCaptcha's image puzzles are NOT solved here (no
#  image-puzzle ML solver is bundled). Low-risk IPs and the
#  official TEST sitekeys pass the checkbox directly and yield a
#  token; riskier traffic gets an image challenge and this flow
#  reports a clear failure with hints instead of guessing.
# ============================================================
from __future__ import annotations

import time
from typing import Optional

from . import config
from .engine import CaptchaResult, open_context

HCAPTCHA_API = "https://js.hcaptcha.com/1/api.js"

CHECKBOX_FRAME = 'iframe[src*="hcaptcha.com"]'
CHECKBOX_SELECTORS = ("#checkbox", 'div[role=checkbox]', ".check")
RESPONSE_SELECTORS = (
    'textarea[name="h-captcha-response"]',
    'textarea[name="g-recaptcha-response"]',
    "#h-captcha-response",
    "#g-recaptcha-response",
)


def _page(sitekey: str) -> str:
    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>ELMINYAWE</title>
    <script src="{HCAPTCHA_API}?hl=en" async defer></script>
</head>
<body>
    <div class="h-captcha" data-sitekey="{sitekey}"></div>
</body>
</html>
"""


def _read_token(page) -> Optional[str]:
    #  the widget injects its own response textareas - scan ALL of them for
    #  the first non-empty value (strict single-selector reads are unreliable)
    try:
        value = page.evaluate(
            """() => {
                const tas = document.querySelectorAll(
                    'textarea[name="h-captcha-response"], '
                  + 'textarea[name="g-recaptcha-response"], '
                  + '#h-captcha-response, #g-recaptcha-response');
                for (const ta of tas) { if (ta.value) return ta.value; }
                return '';
            }"""
        )
        if value:
            return value
    except Exception:
        pass
    for sel in RESPONSE_SELECTORS:
        try:
            value = page.locator(sel).first.input_value(timeout=400)
            if value:
                return value
        except Exception:
            continue
    return None


def _click_checkbox(page) -> bool:
    """Click the hCaptcha checkbox inside its dedicated frame.
    hCaptcha hosts two iframes on newassets.hcaptcha.com; the checkbox
    one carries the #frame=checkbox anchor - target it precisely."""
    for fr in page.frames:
        if "hcaptcha.com" not in fr.url or "frame=checkbox" not in fr.url:
            continue
        for sel in CHECKBOX_SELECTORS:
            try:
                loc = fr.locator(sel)
                if loc.count() > 0:
                    loc.first.click(timeout=2000)
                    return True
            except Exception:
                continue
    #  fallback: first hcaptcha iframe as a whole
    try:
        if page.locator(CHECKBOX_FRAME).count() > 0:
            page.locator(CHECKBOX_FRAME).first.click(timeout=1500)
            return True
    except Exception:
        pass
    return False


def run(browser, url: str, sitekey: str, proxy: Optional[str] = None,
        headless: bool = True, useragent: Optional[str] = None,
        attempts: Optional[int] = None,
        deadline: Optional[float] = None) -> CaptchaResult:
    start_time = time.time()
    effective_attempts = max(1, int(attempts or config.SOLVE_ATTEMPTS))
    context = None
    try:
        context, _ua = open_context(browser, headless, useragent, proxy)
        page = context.new_page()

        url_with_slash = url + "/" if not url.endswith("/") else url
        page_data = _page(sitekey)
        page.route(url_with_slash, lambda route: route.fulfill(body=page_data, status=200))
        page.goto(url_with_slash, timeout=20000)

        clicked = False
        token = None
        for _ in range(effective_attempts):
            if deadline and time.time() > deadline:
                token = None
                break
            token = _read_token(page)
            if token:
                break
            if not clicked:
                clicked = _click_checkbox(page)
            time.sleep(0.8)

        elapsed = round(time.time() - start_time, 3)
        if token:
            return CaptchaResult(token=token, elapsed_time_seconds=elapsed,
                                 status="success", provider="hcaptcha")
        reason = ("checkbox produced no token within the attempt budget; "
                  "hCaptcha's risk engine likely escalated to an image "
                  "puzzle (this engine does not solve image puzzles): use "
                  "a cleaner residential 'proxy' to raise auto-pass odds")
        return CaptchaResult(token=None, elapsed_time_seconds=elapsed,
                             status="failure", reason=reason,
                             provider="hcaptcha")
    except Exception as exc:
        return CaptchaResult(token=None,
                             elapsed_time_seconds=round(time.time() - start_time, 3),
                             status="error",
                             reason=f"{type(exc).__name__}: {exc}",
                             provider="hcaptcha")
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
