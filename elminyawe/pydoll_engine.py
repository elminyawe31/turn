# ============================================================
#  ELMINYAWE pydoll engine (v4.5.0) - optional stealth engine
# ============================================================
#  pydoll (github.com/autoscrape-labs/pydoll) drives Chromium over
#  raw CDP with NO WebDriver at all: no navigator.webdriver, no
#  --enable-automation, no Runtime.enable leak, plus coherent
#  fingerprint injection. When ELMINYAWE_ENGINE=pydoll, Turnstile
#  solves run through this module (sync API on a dedicated loop
#  thread, EzSolver's PersistentSolver pattern adapted); every other
#  captcha kind and the browser pool stay on patchright.
#
#  Recipe (proven, EzSolver-inspired): navigate to the REAL target
#  page, clean its DOM, hook attachShadow to pierce the closed shadow
#  root, explicitly render the widget with turnstile.render() and
#  poll for the token at 200ms. A precise humanized click on the
#  checkbox zone is attempted when the challenge iframe appears.
#
#  Limitations (documented, by design):
#    - authenticated proxies are not supported by Chromium's
#      --proxy-server flag; use unauthenticated VIP/http exits here
#      (the patchright engine handles auth proxies as before);
#    - the persistent browser is launched headless per
#      ELMINYAWE_HEADLESS and reused across solves (recycled by the
#      same worker rules).
# ============================================================
from __future__ import annotations

import logging
import threading
import time
from typing import Optional
from urllib.parse import urlunsplit

from . import config
from .engine import TurnstileResult, parse_proxy

log = logging.getLogger("elminyawe.pydoll")

_INJECT_JS_TEMPLATE = """(() => {
    window.stop();
    document.body.innerHTML = '';
    window._tsToken = null;
    window._tsError = null;
    const origAttach = Element.prototype.attachShadow;
    Element.prototype.attachShadow = function(init) {
        const root = origAttach.call(this, { ...init, mode: 'open' });
        window._tsShadowRoot = root;
        return root;
    };
    const wrap = document.createElement('div');
    wrap.id = '_ts_box';
    wrap.style = 'position:fixed;top:20px;left:20px;z-index:2147483647;';
    document.body.appendChild(wrap);
    window._tsLoad = function () {
        turnstile.render('#_ts_box', {
            sitekey: '__SITEKEY__',
__EXTRA__
            callback: function(token) { window._tsToken = token; },
            'error-callback': function(code) { window._tsError = code; }
        });
    };
    const s = document.createElement('script');
    s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?onload=_tsLoad&render=explicit';
    s.async = true;
    document.head.appendChild(s);
})()"""

_POLL_JS = ("(() => { if (window._tsError) return 'ERR:' + window._tsError; "
            "return window._tsToken || null; })()")

_RECT_JS = """(() => {
    let f = null;
    if (window._tsShadowRoot) f = window._tsShadowRoot.querySelector('iframe');
    if (!f) {
        for (const el of document.querySelectorAll('iframe')) {
            const src = el.src || el.getAttribute('src') || '';
            if (src.includes('challenges.cloudflare.com')) { f = el; break; }
        }
    }
    if (f) {
        const r = f.getBoundingClientRect();
        if (r.width > 50 && r.height > 20)
            return JSON.stringify({x: r.x, y: r.y, w: r.width, h: r.height});
    }
    return null;
})()"""


def _proxy_arg(proxy: Optional[str]) -> Optional[str]:
    """Chromium --proxy-server value from our flexible proxy string.
    Auth credentials cannot ride the flag (Chromium limitation) - they
    are ignored here with a warning; the patchright engine keeps
    supporting authenticated proxies."""
    parsed = parse_proxy(proxy)
    if not parsed:
        return None
    server = parsed.get("server") or ""
    if parsed.get("username"):
        log.warning("pydoll engine: authenticated proxy given - the "
                    "--proxy-server flag cannot carry credentials; "
                    "solving without auth")
    return server or None


class _PydollRuntime:
    """Persistent pydoll browser (sync facade, one tab reused across
    solves - the browser relaunch cost is paid once)."""

    def __init__(self) -> None:
        self._browser = None
        self._tab = None
        self._started = False
        self._lock = threading.Lock()
        self._solves = 0

    def ensure(self):
        """Start the persistent browser (sync API on this thread)."""
        with self._lock:
            if self._started and self._browser is not None:
                return self._tab
            from pydoll.sync import Chrome, ChromiumOptions
            opts = ChromiumOptions()
            if config.PYDOLL_BIN:
                opts.binary_location = config.PYDOLL_BIN

            def _add(arg: str) -> None:
                # ChromiumOptions ships some flags by default; duplicates
                # raise ArgumentAlreadyExistsInOptions
                try:
                    if arg not in getattr(opts, "arguments", []):
                        opts.add_argument(arg)
                except Exception:
                    pass

            # NOTE: pydoll injects its own defaults (e.g. --no-first-run)
            # at launch; duplicating them raises
            # ArgumentAlreadyExistsInOptions. Only container-critical flags
            # that pydoll does NOT add are set here.
            for arg in ("--no-sandbox", "--disable-dev-shm-usage",
                        "--window-size=1280,720", "--mute-audio"):
                _add(arg)
            extra = (config.CHROMIUM_EXTRA_ARGS or "").strip()
            if extra:
                import shlex
                for arg in shlex.split(extra):
                    _add(arg)
            parg = _proxy_arg(config.PYDOLL_PROXY)
            if parg:
                opts.add_argument(f"--proxy-server={parg}")
            self._browser = Chrome(options=opts)
            self._tab = self._browser.start()
            self._started = True
            self._solves = 0
            log.info("pydoll engine ready (bin=%s, proxy=%s)",
                     config.PYDOLL_BIN or "auto", bool(config.PYDOLL_PROXY))
            return self._tab

    def drop(self) -> None:
        with self._lock:
            try:
                if self._browser is not None:
                    self._browser.stop()
            except Exception:
                pass
            self._browser = None
            self._tab = None
            self._started = False

    def recycle_check(self) -> None:
        """Same recycle rules as the patchright workers."""
        if not self._started:
            return
        if self._solves >= config.RECYCLE_SOLVES:
            log.info("pydoll engine recycling browser (solves=%d)",
                     self._solves)
            self.drop()


_RUNTIME = _PydollRuntime()


def _js_value(resp):
    """Unwrap tab.execute_script()'s response to the plain JS value.
    Observed shape: {'id': N, 'result': {'result': {'type': .., 'value': ..}}}
    (dict form on pydoll 3.x); attribute-style objects are also handled."""
    try:
        if isinstance(resp, dict):
            inner = resp.get("result")
            if isinstance(inner, dict):
                inner = inner.get("result")
            if isinstance(inner, dict):
                if "value" in inner:
                    return inner["value"]
                return inner.get("description") or None
            return None
        r = getattr(resp, "result", None)
        inner = getattr(r, "result", None)
        v = getattr(inner, "value", None)
        if v is not None:
            return v
        return r if isinstance(r, (str, int, float, bool, type(None))) else None
    except Exception:
        return None


def _reset_tab() -> None:
    try:
        _RUNTIME._tab.go_to("about:blank", timeout=10)
    except Exception:
        pass


def solve_with_pydoll(url: str, sitekey: str,
                      action: Optional[str] = None,
                      cdata: Optional[str] = None,
                      proxy: Optional[str] = None,
                      useragent: Optional[str] = None,
                      attempts: Optional[int] = None,
                      deadline: Optional[float] = None) -> TurnstileResult:
    """Turnstile through the pydoll engine. Mirrors solve_with()'s
    contract (TurnstileResult, never raises).
    NOTE: the browser is persistent, so its egress proxy comes from
    ELMINYAWE_PYDOLL_PROXY (launch-time); a per-request 'proxy' that
    differs is ignored with a one-time warning."""
    if proxy and str(proxy).strip() != str(config.PYDOLL_PROXY or "").strip():
        log.warning("pydoll engine: per-request proxy ignored (persistent "
                    "browser uses ELMINYAWE_PYDOLL_PROXY=%s)",
                    bool(config.PYDOLL_PROXY))
    start_time = time.time()
    rounds = max(1, min(2, int(attempts or config.SOLVE_ATTEMPTS)))
    try:
        tab = _RUNTIME.ensure()
    except Exception as exc:
        return TurnstileResult(
            None, round(time.time() - start_time, 3), "error",
            f"pydoll launch failed: {type(exc).__name__}: {exc}")

    inject = _INJECT_JS_TEMPLATE.replace("__SITEKEY__", str(sitekey))
    extra = ""
    if action:
        extra += f"\n            action: '{action}',"
    if cdata:
        extra += f"\n            cdata: '{cdata}',"
    inject = inject.replace("__EXTRA__", extra)

    poll_end = time.time() + config.FASTPATH_TIMEOUT
    if deadline:
        poll_end = min(poll_end, deadline)

    try:
        for round_no in range(rounds):
            if deadline and time.time() > deadline:
                break
            try:
                tab.go_to(url if url.endswith("/") else url + "/",
                          timeout=20000)
            except Exception:
                pass  # slow page is fine: window.stop() below aborts it
            tab.execute_script(inject, return_by_value=True)

            clicks = 0
            last_click = 0.0
            t_round = time.time() + config.FASTPATH_TIMEOUT
            if deadline:
                t_round = min(t_round, deadline)
            while time.time() < t_round:
                if deadline and time.time() > deadline:
                    break
                raw = tab.execute_script(_POLL_JS, return_by_value=True)
                value = _js_value(raw)
                if isinstance(value, str) and value.startswith("ERR:"):
                    _RUNTIME._solves += 1
                    return TurnstileResult(
                        None, round(time.time() - start_time, 3), "failure",
                        f"widget error {value[4:]}")
                if isinstance(value, str) and len(value) > 20:
                    _RUNTIME._solves += 1
                    return TurnstileResult(
                        value, round(time.time() - start_time, 3),
                        "success")
                # one precise humanized click when the iframe is there
                if clicks < 3 and (clicks == 0
                                   or time.time() - last_click > 5.0):
                    try:
                        rect_raw = tab.execute_script(
                            _RECT_JS, return_by_value=True)
                        rect_val = _js_value(rect_raw)
                        if isinstance(rect_val, str) and rect_val.startswith("{"):
                            import json as _json
                            rect = _json.loads(rect_val)
                            import random as _random
                            cx = rect["x"] + 28 + _random.uniform(-2.5, 2.5)
                            cy = rect["y"] + rect["h"] / 2.0 \
                                + _random.uniform(-2.5, 2.5)
                            tab.mouse.move(max(0.0, cx - 80),
                                           max(0.0, cy - 20))
                            time.sleep(_random.uniform(0.12, 0.22))
                            tab.mouse.move(cx, cy)
                            time.sleep(_random.uniform(0.06, 0.14))
                            tab.mouse.click(cx, cy)
                            clicks += 1
                            last_click = time.time()
                    except Exception:
                        pass
                time.sleep(0.2)
            if round_no + 1 < rounds:
                try:
                    tab.go_to(url if url.endswith("/") else url + "/",
                              timeout=15000)
                except Exception:
                    try:
                        _reset_tab()
                    except Exception:
                        pass
        _RUNTIME._solves += 1
        _RUNTIME.recycle_check()
        return TurnstileResult(
            None, round(time.time() - start_time, 3), "failure",
            "pydoll: max rounds reached without token")
    except Exception as exc:
        # browser/page may be broken: discard for a clean relaunch
        _RUNTIME.drop()
        return TurnstileResult(
            None, round(time.time() - start_time, 3), "error",
            f"{type(exc).__name__}: {exc}")
