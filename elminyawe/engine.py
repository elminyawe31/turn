# ============================================================
#  ELMINYAWE Engine - Turnstile solving core (v4.0.0)
#  Technique (the well-known local-widget recipe): a stealth
#  browser loads a local page that embeds the Turnstile widget
#  for the target sitekey, then a checkbox click loop polls for
#  the token. v4.0.0 keeps the pooled-browser structure so the
#  same browser is reused across solves instead of being
#  relaunched per request.
#  Hardening kept from the reference recipe:
#    - Docker-safe Chromium launch flags (--no-sandbox,
#      --disable-dev-shm-usage)
#    - browser channel support: chromium / chrome / msedge
#    - per-solve proxy support (parsed into patchright format)
#    - configurable attempts / user-agent / headless
#  v3.3.0 stealth posture (unchanged):
#    - no forced UA by default: headed mode uses the real browser
#      UA; headless mode auto-builds a UA matching the real browser
#      version (navigator.userAgent stays consistent)
#    - GPU stack untouched (no --disable-gpu) so WebGL/WebGPU
#      fingerprints stay identical to a real browser
#    - v4.0.0: the UA (when explicitly provided) is applied at the
#      CONTEXT level instead of a launch flag - cleaner and equal
#      in both modes; default posture is untouched.
# ============================================================
from __future__ import annotations

import os
import shlex
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

from patchright.sync_api import sync_playwright

from . import config

#  Fallback UA used ONLY to derive a major version for the headless
#  auto-UA when the browser binary cannot be queried.
FALLBACK_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
UA_TEMPLATE = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
)

# Flags that keep Chromium stable inside containers.
#  --disable-gpu / --disable-software-rasterizer are deliberately ABSENT
#  (killing the GPU stack degrades WebGL/WebGPU fingerprints).
DOCKER_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--no-first-run",
    "--no-default-browser-check",
    "--window-size=1280,720",
]

# Browser channel per browser_type (chromium = full build with the new
# headless mode; chrome/msedge = system-installed browsers when present)
CHANNELS = {
    "chromium": "chromium",
    "chrome": "chrome",
    "msedge": "msedge",
}


def parse_proxy(proxy: Optional[str]) -> Optional[dict]:
    """
    Accepts:  host:port | scheme://host:port | scheme://user:pass@host:port
    Returns:  patchright proxy dict, or None when empty/invalid.
    """
    if not proxy or not str(proxy).strip():
        return None
    raw = str(proxy).strip()
    if "://" not in raw:
        raw = "http://" + raw
    # socks5h (DNS-through-proxy, requests-style) is not a Chromium scheme:
    # the browser always resolves through a socks5 proxy anyway.
    if raw.lower().startswith("socks5h://"):
        raw = "socks5://" + raw[len("socks5h://"):]
    try:
        parts = urlsplit(raw)
        if not parts.hostname:
            return None
        default_port = 443 if parts.scheme == "https" else 80
        server = f"{parts.scheme or 'http'}://{parts.hostname}:{parts.port or default_port}"
        out = {"server": server}
        if parts.username:
            out["username"] = parts.username
        if parts.password:
            out["password"] = parts.password
        return out
    except Exception:
        return None


def build_launch_args() -> list:
    """Docker-safe Chromium args + operator-provided extras."""
    args = list(DOCKER_ARGS)
    extra = (config.CHROMIUM_EXTRA_ARGS or "").strip()
    if extra:
        args.extend(shlex.split(extra))
    return args


@dataclass
class CaptchaResult:
    """Generic result for recaptcha / hcaptcha flows."""
    token: Optional[str]
    elapsed_time_seconds: float
    status: str                    # success | failure | error | busy
    reason: Optional[str] = None
    provider: str = "generic"
    info: dict = field(default_factory=dict)


@dataclass
class TurnstileResult:
    turnstile_value: Optional[str]
    elapsed_time_seconds: float
    status: str                    # success | failure | error | busy | cancelled
    reason: Optional[str] = None


HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>ELMINYAWE</title>
    <script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async></script>
    <script>
        async function fetchIP() {
            try {
                const response = await fetch('https://api64.ipify.org?format=json');
                const data = await response.json();
                document.getElementById('ip-display').innerText = `Your IP: ${data.ip}`;
            } catch (error) {
                console.error('Error fetching IP:', error);
                document.getElementById('ip-display').innerText = 'Failed to fetch IP';
            }
        }
        window.onload = fetchIP;
    </script>
</head>
<body>
    <!-- cf turnstile -->
    <p id="ip-display">Fetching your IP...</p>
</body>
</html>
"""


def auto_ua(browser) -> str:
    """Headless + no explicit UA -> UA built from the REAL browser major
    version so navigator.userAgent and the binary always agree."""
    major = ""
    try:
        major = str(browser.version or "").split(".")[0]
    except Exception:
        pass
    if not major or not major.isdigit():
        major = FALLBACK_UA.split("Chrome/")[1].split(".")[0]
    return UA_TEMPLATE.format(major=major)


def launch_browser(channel: str, headless: bool):
    """Start patchright + launch the browser. Returns (playwright, browser).
    Caller MUST eventually call close_browser() (safe on partial values)."""
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(
            channel=CHANNELS.get(channel, "chromium"),
            headless=headless,
            args=build_launch_args(),
        )
    except Exception:
        try:
            pw.stop()
        except Exception:
            pass
        raise
    return pw, browser


def close_browser(pw, browser) -> None:
    for obj, meth in ((browser, "close"), (pw, "stop")):
        if obj is not None:
            try:
                getattr(obj, meth)()
            except Exception:
                pass


def open_context(browser, headless: bool, useragent: Optional[str] = None,
                 proxy: Optional[str] = None):
    """New browser context with the v3.3.0 UA policy. Returns (context, ua)."""
    context_kwargs = {"proxy": parse_proxy(proxy)}
    ua = useragent or config.ELMINYAWE_UA or None
    if not ua and headless:
        ua = auto_ua(browser)
    if ua:
        context_kwargs["user_agent"] = ua
    return browser.new_context(**context_kwargs), ua


def _click_turnstile(page) -> Optional[str]:
    """Interactive-click strategies for the Turnstile widget (v4.1.0).

    Cloudflare's interactive checkbox lives INSIDE the challenges iframe,
    near its left edge, vertically centered. Clicking the wrapper div's
    center (the v3.x approach) stopped hitting the checkbox after the 2026
    widget redesign, so we now:
      1) locate the challenges.cloudflare.com iframe and sweep click
         positions across its checkbox zone, checking for the token after
         every click;
      2) fall back to the legacy wrapper-div click.
    Returns the token string the moment it appears, else None."""
    # strategy 1: precise clicks inside the challenge iframe
    try:
        for handle in page.query_selector_all("iframe"):
            try:
                src = (handle.get_attribute("src") or "")
                if "challenges.cloudflare.com" not in src:
                    continue
                box = handle.bounding_box()
                if not box or not box.get("width"):
                    continue
                mid_y = box["y"] + box["height"] / 2.0
                # sweep plausible checkbox x-offsets (compact + normal)
                for dx in (28, 22, 34, 18, 40, 15, 45):
                    try:
                        page.mouse.click(box["x"] + dx, mid_y)
                    except Exception:
                        pass
                    try:
                        val = page.input_value(
                            "[name=cf-turnstile-response]", timeout=1200)
                        if val:
                            return val
                    except Exception:
                        pass
            except Exception:
                continue
    except Exception:
        pass
    # strategy 2: legacy wrapper click (widget shrunk for center hits)
    try:
        page.eval_on_selector(
            "//div[@class='cf-turnstile']", "el => el.style.width = '70px'")
    except Exception:
        pass
    try:
        page.locator("//div[@class='cf-turnstile']").click(timeout=1000)
    except Exception:
        pass
    try:
        val = page.input_value("[name=cf-turnstile-response]", timeout=1500)
        if val:
            return val
    except Exception:
        pass
    return None


# --------------------------------------------------------------- v4.5.0 fast path
#  EzSolver-inspired schedule (github.com/ismoiloffS/EzSolver, MIT):
#  render-injection semantics + ONE precise humanized click + tight token
#  polling, on top of OUR local-fulfill page and pooled browser.
_FAST_POLL_JS = """
    (() => {
        const el = document.querySelector('[name=cf-turnstile-response]');
        if (el && el.value && el.value.length > 20) return el.value;
        if (window._tsToken) return window._tsToken;
        const f = document.querySelector("iframe[src*='challenges.cloudflare.com']");
        if (!f) return null;
        const r = f.getBoundingClientRect();
        if (r.width > 50 && r.height > 20)
            return JSON.stringify({x: r.x, y: r.y, w: r.width, h: r.height});
        return null;
    })()
"""


def _fast_click(page, rect: dict) -> None:
    """One humanized precise click on the checkbox zone (left edge of the
    challenge iframe, vertically centered) - the position Cloudflare keeps
    stable across 2026 widget redesigns."""
    import random
    try:
        cx = rect["x"] + 28 + random.uniform(-2.5, 2.5)
        cy = rect["y"] + rect["h"] / 2.0 + random.uniform(-2.5, 2.5)
        page.mouse.move(max(0.0, cx - 80), max(0.0, cy - 20))
        time.sleep(random.uniform(0.12, 0.22))
        page.mouse.move(cx, cy)
        time.sleep(random.uniform(0.06, 0.14))
        page.mouse.click(cx, cy)
    except Exception:
        pass


def solve_fast_with(browser, url: str, sitekey: str,
                    action: Optional[str] = None, cdata: Optional[str] = None,
                    proxy: Optional[str] = None, headless: bool = True,
                    useragent: Optional[str] = None,
                    timeout: Optional[float] = None,
                    deadline: Optional[float] = None) -> Optional[str]:
    """v4.5.0 fast path: token or None (never raises). Runs the SAME
    local-fulfill page as solve_with but with the tight schedule: instant
    iframe polling, one precise click (up to 3, 5s apart) and 200ms token
    polling instead of 3.5s blocking waits. Typical solve: 5-12s."""
    context = None
    try:
        context, _ua = open_context(browser, headless, useragent, proxy)
        page = context.new_page()
        url_with_slash = url + "/" if not url.endswith("/") else url
        turnstile_div = (
            '<div class="cf-turnstile" style="background: white;" '
            f'data-sitekey="{sitekey}"'
            + (f' data-action="{action}"' if action else "")
            + (f' data-cdata="{cdata}"' if cdata else "")
            + "></div>"
        )
        page_data = HTML_TEMPLATE.replace("<!-- cf turnstile -->", turnstile_div)
        page.route(url_with_slash, lambda route: route.fulfill(body=page_data, status=200))
        page.goto(url_with_slash, timeout=15000)

        t_end = time.time() + max(3.0, float(timeout or config.FASTPATH_TIMEOUT))
        if deadline:
            t_end = min(t_end, deadline)
        clicks = 0
        last_click = 0.0
        rect = None
        while time.time() < t_end:
            raw = page.evaluate(_FAST_POLL_JS)
            if raw and not str(raw).startswith("{"):
                return str(raw)                      # token captured
            if raw and str(raw).startswith("{"):
                try:
                    import json as _json
                    rect = _json.loads(raw)
                except Exception:
                    pass
            now = time.time()
            if rect and (clicks == 0 or now - last_click > 5.0) and clicks < 3:
                _fast_click(page, rect)
                clicks += 1
                last_click = now
            time.sleep(0.2)
        return None
    except Exception:
        return None
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass


def solve_with(browser, url: str, sitekey: str, action: Optional[str] = None,
               cdata: Optional[str] = None, proxy: Optional[str] = None,
               headless: bool = True, useragent: Optional[str] = None,
               attempts: Optional[int] = None,
               channel: Optional[str] = None,
               deadline: Optional[float] = None) -> TurnstileResult:
    """Run one Turnstile solve on an ALREADY-LAUNCHED browser (pooled).
    `channel` is accepted for signature symmetry; the pool guarantees the
    browser was launched with the requested channel.
    v4.3.0: `deadline` (wall-clock epoch seconds) bounds the attempt loop —
    a slow/hanging proxy used to keep the worker busy far beyond the API's
    hard limit (the smailpro starvation case); now the loop exits cleanly
    and the worker frees itself on time."""
    del channel  # informational only
    start_time = time.time()
    effective_attempts = max(1, int(attempts or config.SOLVE_ATTEMPTS))
    context = None
    try:
        # v4.5.0 fast path: one tight-scheduled attempt first (renders +
        # single precise click + 200ms polling, 5-25s). On any timeout or
        # hiccup the classic loop below runs completely unchanged, so the
        # proven v4.4.x robustness is never traded away.
        if config.FASTPATH_ENABLED:
            fast_token = solve_fast_with(
                browser, url, sitekey, action=action, cdata=cdata,
                proxy=proxy, headless=headless, useragent=useragent,
                timeout=config.FASTPATH_TIMEOUT, deadline=deadline)
            if fast_token:
                return TurnstileResult(
                    turnstile_value=fast_token,
                    elapsed_time_seconds=round(time.time() - start_time, 3),
                    status="success",
                )
        context, _ua = open_context(browser, headless, useragent, proxy)
        page = context.new_page()

        url_with_slash = url + "/" if not url.endswith("/") else url

        turnstile_div = (
            '<div class="cf-turnstile" style="background: white;" '
            f'data-sitekey="{sitekey}"'
            + (f' data-action="{action}"' if action else "")
            + (f' data-cdata="{cdata}"' if cdata else "")
            + "></div>"
        )
        page_data = HTML_TEMPLATE.replace("<!-- cf turnstile -->", turnstile_div)

        page.route(url_with_slash, lambda route: route.fulfill(body=page_data, status=200))
        # v4.3.0: explicit bounded navigation (default 30s was the only
        # guard; with a hanging proxy this is the polite cut-off)
        page.goto(url_with_slash, timeout=20000)

        # wait until the challenge iframe actually exists before clicking
        try:
            page.wait_for_selector(
                "iframe[src*='challenges.cloudflare.com']", timeout=8000)
        except Exception:
            pass

        turnstile_value = None
        for attempt_no in range(effective_attempts):
            # v4.3.0: hard wall-clock deadline — a hanging proxy can no
            # longer hold the pooled worker past the API hard limit
            if deadline and time.time() > deadline:
                return TurnstileResult(
                    turnstile_value=None,
                    elapsed_time_seconds=round(time.time() - start_time, 3),
                    status="failure",
                    reason="solve deadline exceeded (slow or hanging proxy)",
                )
            # wait for the token to appear (auto-solve or click result).
            # wait_for_function polls until the hidden input actually holds
            # a token — essential pacing: api.js needs ~1-3s to finish its
            # proof-of-work, and instant re-polls would exhaust attempts
            # before the widget ever answers (a real v4.1.0 regression fix).
            try:
                page.wait_for_function(
                    "() => { const el = document.querySelector"
                    "('[name=cf-turnstile-response]');"
                    " return !!(el && el.value && el.value.length > 20); }",
                    timeout=3500)
                turnstile_value = page.input_value(
                    "[name=cf-turnstile-response]", timeout=1500)
                if turnstile_value:
                    break
            except Exception:
                pass
            # nothing yet: run the interactive click strategies once, then
            # let the next cycle's wait cover the challenge reaction time
            clicked_token = _click_turnstile(page)
            if clicked_token:
                turnstile_value = clicked_token
                break
            # a widget that stays empty for many cycles is usually stuck in
            # an error/expired state: give it one fresh render mid-run
            if attempt_no == max(3, effective_attempts // 2):
                try:
                    page.reload(wait_until="domcontentloaded", timeout=15000)
                    try:
                        page.wait_for_selector(
                            "iframe[src*='challenges.cloudflare.com']",
                            timeout=8000)
                    except Exception:
                        pass
                except Exception:
                    pass

        elapsed = round(time.time() - start_time, 3)
        if turnstile_value:
            return TurnstileResult(
                turnstile_value=turnstile_value,
                elapsed_time_seconds=elapsed,
                status="success",
            )
        return TurnstileResult(
            turnstile_value=None,
            elapsed_time_seconds=elapsed,
            status="failure",
            reason="Max attempts reached without token retrieval",
        )
    except Exception as exc:
        elapsed = round(time.time() - start_time, 3)
        return TurnstileResult(
            turnstile_value=None,
            elapsed_time_seconds=elapsed,
            status="error",
            reason=f"{type(exc).__name__}: {exc}",
        )
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass


class TurnstileSolver:
    """Standalone one-shot solver (a fresh browser per solve).

    The API uses the pooled engine instead; this class is kept for
    drop-in compatibility with v3.x embedders and for tests."""

    def __init__(self, headless: bool = True, useragent: Optional[str] = None,
                 browser_type: str = "chromium", attempts: Optional[int] = None):
        self.headless = bool(headless)
        self.useragent = useragent or config.ELMINYAWE_UA or None
        self.browser_type = browser_type
        self.attempts = max(1, int(attempts or config.SOLVE_ATTEMPTS))

    def solve(self, url: str, sitekey: str, action: Optional[str] = None,
              cdata: Optional[str] = None, proxy: Optional[str] = None) -> TurnstileResult:
        pw = browser = None
        try:
            pw, browser = launch_browser(self.browser_type, self.headless)
            return solve_with(
                browser, url=url, sitekey=sitekey, action=action, cdata=cdata,
                proxy=proxy, headless=self.headless, useragent=self.useragent,
                attempts=self.attempts, channel=self.browser_type,
            )
        except Exception as exc:
            return TurnstileResult(
                turnstile_value=None,
                elapsed_time_seconds=0.0,
                status="error",
                reason=f"{type(exc).__name__}: {exc}",
            )
        finally:
            close_browser(pw, browser)
