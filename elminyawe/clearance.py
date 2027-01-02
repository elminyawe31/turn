# ============================================================
#  ELMINYAWE Clearance mode (v4.0.0, EXPERIMENTAL)
#  v3.x only produced Turnstile tokens on a synthetic widget
#  page. Clearance mode navigates the REAL target URL with the
#  stealth browser and waits until the challenge passes, then
#  returns the cookies (cf_clearance included), the User-Agent
#  that must be reused with those cookies, and any Turnstile
#  token the page produced on the way.
#
#  Usage contract (standard clearance-cookie rules):
#    - replay the request with the SAME user_agent returned here;
#    - cf_clearance is bound to the browser's IP: use the same
#      proxy for replay if one was used here;
#    - tokens are single-use; cookies are the durable artifact.
# ============================================================
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

from . import config
from .engine import open_context


@dataclass
class ClearanceOutcome:
    status: str                       # success | failure | error | busy
    url: Optional[str] = None
    token: Optional[str] = None
    cf_clearance: Optional[str] = None
    cookies: dict = field(default_factory=dict)
    user_agent: Optional[str] = None
    http_status: Optional[int] = None
    elapsed: float = 0.0
    reason: Optional[str] = None


TOKEN_INPUT = 'input[name="cf-turnstile-response"]'
IFRAME_SEL = 'iframe[src*="challenges.cloudflare.com"]'


def _page_on_challenge(page) -> bool:
    try:
        url = page.url or ""
        title = (page.title() or "").lower()
        return (
            "/cdn-cgi/challenge-platform/" in url
            or "just a moment" in title
            or "attention required" in title
        )
    except Exception:
        return False


def _read_token(page) -> Optional[str]:
    try:
        value = page.input_value(TOKEN_INPUT, timeout=500)
        if value:
            return value
    except Exception:
        pass
    try:
        for fr in page.frames:
            if fr is page.main_frame:
                continue
            try:
                value = fr.locator(TOKEN_INPUT).input_value(timeout=300)
                if value:
                    return value
            except Exception:
                continue
    except Exception:
        pass
    return None


def _try_click(page) -> bool:
    """Click the Turnstile checkbox if a widget is present."""
    try:
        if page.locator(IFRAME_SEL).count() == 0:
            return False
    except Exception:
        return False
    #  coordinate click on the widget (checkbox sits ~30px from the edge)
    try:
        bb = page.locator(IFRAME_SEL).first.bounding_box()
        if bb:
            page.mouse.move(bb["x"] + 30, bb["y"] + bb["height"] / 2, steps=10)
            time.sleep(0.1)
            page.mouse.down()
            time.sleep(0.08)
            page.mouse.up()
            return True
    except Exception:
        pass
    try:
        page.locator(IFRAME_SEL).first.click(timeout=1000)
        return True
    except Exception:
        return False


def run_clearance(browser, url: str, wait: float = 45.0,
                  proxy: Optional[str] = None, useragent: Optional[str] = None,
                  headless: bool = True) -> ClearanceOutcome:
    """Navigate the REAL page and wait for the challenge to clear."""
    t0 = time.time()
    wait = max(5.0, min(float(wait or config.CLEARANCE_WAIT_DEFAULT), 180.0))
    context = None
    try:
        context, ua = open_context(browser, headless, useragent, proxy)
        page = context.new_page()
        resp = page.goto(url, wait_until="domcontentloaded", timeout=int(wait * 1000))
        http_status = resp.status if resp is not None else None

        deadline = time.time() + wait
        token = None
        cleared = False
        no_challenge = False
        last_click = 0.0

        while time.time() < deadline:
            try:
                cookies = {c["name"]: c["value"] for c in context.cookies()}
                if "cf_clearance" in cookies:
                    cleared = True
                    break
            except Exception:
                pass

            token = _read_token(page)
            if token:
                break

            #  page reachable without any challenge at all?
            if (not _page_on_challenge(page) and http_status
                    and http_status < 400):
                try:
                    if page.locator(IFRAME_SEL).count() == 0:
                        no_challenge = True
                        break
                except Exception:
                    pass

            now = time.time()
            if now - last_click > 2.5:
                if _try_click(page):
                    last_click = now
            time.sleep(0.35)

        cookies = {}
        try:
            cookies = {c["name"]: c["value"] for c in context.cookies()}
        except Exception:
            pass
        try:
            ua = page.evaluate("() => navigator.userAgent") or ua
        except Exception:
            pass

        elapsed = round(time.time() - t0, 3)
        if cleared or token or no_challenge:
            return ClearanceOutcome(
                status="success", url=url, token=token,
                cf_clearance=cookies.get("cf_clearance"),
                cookies=cookies, user_agent=ua,
                http_status=http_status, elapsed=elapsed,
                reason=("no challenge detected on the page - nothing to solve"
                        if no_challenge else None),
            )
        reason = (
            "no cf_clearance within the wait window; the challenge did "
            "not clear (fingerprint/IP risk or interactive challenge "
            "rejected the clicks)"
        )
        return ClearanceOutcome(
            status="failure", url=url, token=token,
            cf_clearance=cookies.get("cf_clearance"),
            cookies=cookies, user_agent=ua,
            http_status=http_status, elapsed=elapsed, reason=reason,
        )
    except Exception as exc:
        return ClearanceOutcome(
            status="error", url=url,
            reason=f"{type(exc).__name__}: {exc}",
            elapsed=round(time.time() - t0, 3),
        )
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
