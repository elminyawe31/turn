# ============================================================
#  ELMINYAWE Browser Pool (v4.5.2)
#  Hardened production pool:
#    - Self-healing Xvfb (:99) + automatic headless fallback if no XServer
#      is available (eliminates "without having a XServer running").
#    - Subprocess-isolated V8 fast layer with hard kill timeout (can never
#      freeze uvicorn/FastAPI or segfault the API process).
#    - Explicit dead-proxy fallback works even when V8 is disabled.
#    - Warmup-ready via start_pool() + get_proxy_pool().ensure() at boot.
# ============================================================
from __future__ import annotations

import logging
import multiprocessing
import os
import queue
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from . import config
from .engine import (
    TurnstileResult,
    close_browser,
    launch_browser,
    solve_with,
)

log = logging.getLogger("elminyawe.pool")

_QUEUE: "queue.Queue" = queue.Queue()
_START_LOCK = threading.Lock()
_STARTED = False
_STATES = []          # one dict per worker, for /health
_STATES_LOCK = threading.Lock()
_XVFB_LOCK = threading.Lock()
_XVFB_PROC = None

LAUNCH_RETRIES = 3
LAUNCH_RETRY_DELAY = 1.5


def _ensure_xvfb_display() -> bool:
    """Guarantee a working X11 DISPLAY for headed Chromium even when the
    container bypassed start.sh (e.g. direct `python launch.py`)."""
    global _XVFB_PROC
    if os.name != "posix":
        return True
    disp = (os.environ.get("DISPLAY") or "").strip()
    if disp:
        dnum = disp.lstrip(":").split(".", 1)[0]
        if dnum.isdigit() and os.path.exists(f"/tmp/.X11-unix/X{dnum}"):
            return True
    with _XVFB_LOCK:
        disp = (os.environ.get("DISPLAY") or "").strip()
        if disp:
            dnum = disp.lstrip(":").split(".", 1)[0]
            if dnum.isdigit() and os.path.exists(f"/tmp/.X11-unix/X{dnum}"):
                return True
        xvfb_bin = shutil.which("Xvfb")
        if not xvfb_bin:
            return False
        try:
            for p in ("/tmp/.X99-lock", "/tmp/.X11-unix/X99"):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            os.makedirs("/tmp/.X11-unix", exist_ok=True)
            _XVFB_PROC = subprocess.Popen(
                [xvfb_bin, ":99", "-screen", "0", "1280x720x24", "-ac", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(16):
                if os.path.exists("/tmp/.X11-unix/X99"):
                    os.environ["DISPLAY"] = ":99"
                    log.info("auto-started Xvfb on :99 (pid=%d)", _XVFB_PROC.pid)
                    return True
                if _XVFB_PROC.poll() is not None:
                    break
                time.sleep(0.2)
        except Exception as exc:
            log.warning("auto-start Xvfb failed: %s", exc)
        return False


# ------------------------------------------------------------- smart proxy pool
_PROXY_POOL = None                   # FreeProxyPool | False (disabled) | None
_PROXY_POOL_LOCK = threading.Lock()


def get_proxy_pool():
    """Lazy singleton of the smart free-proxy pool (None = disabled)."""
    global _PROXY_POOL
    if not config.PROXY_POOL_ENABLED:
        return None
    if _PROXY_POOL is not None:
        return _PROXY_POOL or None
    with _PROXY_POOL_LOCK:
        if _PROXY_POOL is not None:
            return _PROXY_POOL or None
        try:
            from .proxy_pool import FreeProxyPool
            _PROXY_POOL = FreeProxyPool(
                profile=config.PROXY_POOL_PROFILE,
                target_size=config.PROXY_POOL_TARGET,
                state_file=config.PROXY_POOL_STATE,
                extra_sources=config.PROXY_POOL_SOURCES,
                precheck_timeout=config.PROXY_POOL_PRECHECK_TIMEOUT,
                harvest_concurrency=config.PROXY_POOL_HARVEST_CONCURRENCY,
                harvest_min_interval=config.PROXY_POOL_HARVEST_MIN_INTERVAL,
                max_harvests_per_hour=config.PROXY_POOL_MAX_HARVESTS_PER_HOUR,
                refresh_min_interval=config.PROXY_POOL_REFRESH_MIN_INTERVAL,
                cooldown_ok=config.PROXY_POOL_COOLDOWN_OK,
                cooldown_fail=config.PROXY_POOL_COOLDOWN_FAIL,
                window_seconds=config.PROXY_POOL_WINDOW,
                max_uses_per_window=config.PROXY_POOL_MAX_USES_WINDOW,
                max_uses_total=config.PROXY_POOL_MAX_USES_TOTAL,
                lease_ttl=config.PROXY_POOL_LEASE_TTL,
            )
        except Exception as exc:
            log.warning("proxy pool init failed: %s", exc)
            _PROXY_POOL = False
        return _PROXY_POOL or None


def _lease_proxy():
    pool = get_proxy_pool()
    if not pool:
        return None
    try:
        pool.ensure()
        return pool.acquire()
    except Exception:
        return None


def _lease_verified_proxy(max_candidates: int = 4, budget_s: float = None):
    pl = get_proxy_pool()
    if not pl:
        return None
    try:
        pl.ensure()
        return pl.lease_verified(max_candidates=max_candidates,
                                 budget_s=budget_s)
    except Exception:
        return None


# ------------------------------------------------------------- v4.5.0 VIP exits
_VIP_IDX = 0
_VIP_LOCK = threading.Lock()
_VIP_STATS = {"ok": 0, "fail": 0, "precheck_fail": 0, "last_proxy": None,
              "last_result": None, "last_used": None}


def _vip_pick(vips: list) -> str:
    global _VIP_IDX
    with _VIP_LOCK:
        url = vips[_VIP_IDX % len(vips)]
        _VIP_IDX += 1
        return url


def _vip_stat(key: str) -> None:
    with _VIP_LOCK:
        _VIP_STATS[key] = int(_VIP_STATS.get(key, 0)) + 1
        _VIP_STATS["last_used"] = time.time()


def _vip_feedback(ok: bool, proxy_url: str, elapsed=None) -> None:
    with _VIP_LOCK:
        _VIP_STATS["ok" if ok else "fail"] = \
            int(_VIP_STATS["ok" if ok else "fail"]) + 1
        _VIP_STATS["last_proxy"] = proxy_url
        _VIP_STATS["last_result"] = "ok" if ok else "fail"
        _VIP_STATS["last_used"] = time.time()


def vip_status() -> dict:
    with _VIP_LOCK:
        return {"configured": len(config.PROXY_VIP_LIST),
                "stats": dict(_VIP_STATS)}


def _lease_auto(attempt: int) -> Optional[dict]:
    vips = list(config.PROXY_VIP_LIST)
    if attempt < len(vips):
        url = _vip_pick(vips)
        checked = None
        pl = get_proxy_pool()
        if pl is not None:
            try:
                checked = bool(pl.quick_check(
                    url, timeout=config.PROXY_POOL_PRECHECK_TIMEOUT))
            except Exception:
                checked = None
        if checked is False:
            _vip_stat("precheck_fail")
            log.info("VIP %s failed the pre-use check - falling through "
                     "(never evicted)", url)
        else:
            _vip_stat("ok" if checked else "unchecked")
            return {"proxy": url, "source": "vip",
                    "precheck": bool(checked)}
    if config.PROXY_POOL_ENABLED:
        lease = _lease_verified_proxy()
        if lease:
            lease["source"] = "pool"
            return lease
    return None


# ------------------------------------------------------- v4.5.2 isolated V8
_V8_OK = None
#  Test-only hook: when True, the binding runs in-process instead of a
#  spawned subprocess so unit tests can monkeypatch sys.modules (spawned
#  interpreters always re-import the real module). Production stays spawn.
_V8_INPROC = False
_V8_LOCK = threading.Lock()
_V8_STATS = {"attempts": 0, "ok": 0, "fail": 0,
             "last_error": None, "last_used": None}
_V8_RECENT: list = []


def v8_status() -> dict:
    with _V8_LOCK:
        return {
            "enabled": bool(config.V8_ENABLED),
            "binding": (None if _V8_OK is None else bool(_V8_OK)),
            "attempts": int(_V8_STATS["attempts"]),
            "ok": int(_V8_STATS["ok"]),
            "fail": int(_V8_STATS["fail"]),
            "last_error": _V8_STATS["last_error"],
            "last_used": _V8_STATS["last_used"],
            "recent": list(_V8_RECENT[-5:]),
        }


def _v8_record(label, proxy, ok, err, elapsed, instant):
    with _V8_LOCK:
        _V8_STATS["attempts"] = int(_V8_STATS["attempts"]) + 1
        key = "ok" if ok else "fail"
        _V8_STATS[key] = int(_V8_STATS[key]) + 1
        _V8_STATS["last_error"] = None if ok else err
        _V8_STATS["last_used"] = time.time()
        _V8_RECENT.append({
            "via": label,
            "proxy": (str(proxy)[:64] if proxy else None),
            "elapsed_s": round(elapsed, 2),
            "instant": bool(instant),
            "outcome": ("token" if ok else (err or "failed")),
        })
        del _V8_RECENT[:-8]


def _normalize_v8_proxy(px) -> Optional[str]:
    if not px:
        return None
    px = str(px).strip()
    if not px:
        return None
    if "://" not in px:
        px = "http://" + px
    return px


def _v8_subproc_worker(out_q, kwargs):
    """Top-level spawn worker so a hanging or crashing native V8 binding can
    NEVER freeze or kill the FastAPI server process."""
    try:
        from cloudflare_challenge_solver import turnstile as _v8solve
    except ImportError:
        out_q.put(("import_error", None, "binding not installed"))
        return
    try:
        out = _v8solve(**kwargs)
        token = out.get("token") if isinstance(out, dict) else None
        if not token:
            token = getattr(out, "token", None)
        if token:
            out_q.put(("ok", str(token), None))
        else:
            out_q.put(("no_token", None, "no_token: binding returned no turnstile token"))
    except Exception as exc:
        out_q.put(("err", None, f"{type(exc).__name__}: {str(exc)[:180]}"))


def _v8_call(proxy: Optional[str], p: dict, wait: float) -> tuple:
    global _V8_OK
    if _V8_OK is False:
        return None, "binding not installed"
    kwargs = {
        "url": p["url"],
        "sitekey": (p.get("sitekey") or None),
        "action": (p.get("action") or None),
        "cdata": (p.get("cdata") or None),
        "proxy": proxy,
        "wait": wait,
    }
    if _V8_INPROC:
        # test-only path: same worker function, in-process queue so the
        # monkeypatched sys.modules entry is visible to the worker
        out_q = queue.Queue(maxsize=1)
        _v8_subproc_worker(out_q, kwargs)
        try:
            status, token, err = out_q.get_nowait()
        except Exception:
            return None, "v8 in-process run produced no outcome"
    else:
        ctx = multiprocessing.get_context("spawn")
        out_q = ctx.Queue(maxsize=1)
        proc = ctx.Process(target=_v8_subproc_worker, args=(out_q, kwargs), daemon=True)
        proc.start()
        proc.join(timeout=max(4.0, float(wait) + 4.0))
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=2.0)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=1.0)
            return None, "v8 subprocess timed out (killed cleanly)"
        try:
            status, token, err = out_q.get_nowait()
        except Exception:
            return None, f"v8 subprocess exited code={proc.exitcode}"
    if status == "import_error":
        with _V8_LOCK:
            _V8_OK = False
        return None, err
    with _V8_LOCK:
        if _V8_OK is None:
            _V8_OK = True
    return token, err


def _auto_head() -> list:
    head = []
    if config.PROXY_VIP_LIST:
        head.append(("vip", _normalize_v8_proxy(
            _vip_pick(list(config.PROXY_VIP_LIST)))))
    if config.PROXY_POOL_ENABLED:
        lease = _lease_verified_proxy(max_candidates=2,
                                      budget_s=config.POOL_LEASE_BUDGET_S)
        if lease:
            head.append(("pool", lease["proxy"]))
    return head


def _v8_fast_layer(params: dict, deadline: float, auto: bool, explicit: bool):
    if not config.V8_ENABLED or _V8_OK is False:
        return None, False
    phase_end = min(deadline, time.time() + config.V8_PHASE_BUDGET)
    calls = 0
    switched = False

    def attempt(label, px):
        nonlocal calls
        if calls >= config.V8_ATTEMPTS or time.time() >= phase_end - 4.0:
            return None, False
        wait = min(float(config.V8_TIMEOUT),
                   max(3.0, phase_end - time.time()))
        t0 = time.time()
        token, err = _v8_call(px, params, wait)
        elapsed = time.time() - t0
        instant = elapsed < float(config.V8_INSTANT_S)
        calls += 1
        _v8_record(label, px, bool(token), err, elapsed, instant)
        if token:
            log.info("v8 fast layer: token in %.1fs via %s", elapsed, label)
            return (TurnstileResult(str(token), round(elapsed, 3),
                                    "success", "v8 browserless layer"), False)
        log.info("v8 fast layer: %s attempt via %s failed in %.1fs (%s)",
                 "instant" if instant else "waited", label, elapsed,
                 (err or "?")[:140])
        return None, instant

    if explicit:
        px = _normalize_v8_proxy(params.get("proxy"))
        res, instant = attempt("explicit", px)
        if res:
            return res, switched
        if instant and config.PROXY_FALLBACK:
            switched = True
            log.info("v8 fast layer: explicit proxy cannot connect -> "
                     "ELMINYAWE_PROXY_FALLBACK hands this job to the "
                     "auto cascade (VIP -> pool -> direct)")
        else:
            return None, switched

    if auto or switched:
        for label, px in _auto_head():
            res, _ = attempt(label, px)
            if res:
                return res, switched

    direct_failures = 0
    while direct_failures < config.V8_DIRECT_ATTEMPTS:
        res, instant = attempt("direct", None)
        if res:
            return res, switched
        direct_failures += 1
        if instant:
            break
    return None, switched


def _is_dead_explicit_error(reason: str, elapsed_s: float) -> bool:
    low = (reason or "").lower()
    if elapsed_s <= 28.0 and any(k in low for k in (
        "err_proxy", "err_tunnel", "err_connection", "err_timed_out",
        "proxy", "tunnel", "timeout", "timed out", "refused", "reset",
    )):
        return True
    return False


def _artifact_ok(kind: str, result) -> bool:
    status = str(getattr(result, "status", "") or "").lower()
    if status != "success":
        return False
    if kind == "clearance":
        return bool(getattr(result, "cf_clearance", None))
    return bool(getattr(result, "token", None)
                or getattr(result, "turnstile_value", None))


def _release_proxy(proxy_url, success, elapsed=None):
    pool = get_proxy_pool()
    if not pool or not proxy_url:
        return
    try:
        pool.release(proxy_url, success, elapsed=elapsed)
    except Exception:
        pass


def proxy_pool_status() -> dict:
    pool = get_proxy_pool()
    if not pool:
        return {"enabled": bool(config.PROXY_POOL_ENABLED), "alive": 0,
                "note": "proxy pool disabled", "vip": vip_status(),
                "v8": v8_status()}
    try:
        pool.ensure()
        st = pool.status()
        st["enabled"] = True
        st["vip"] = vip_status()
        st["v8"] = v8_status()
        return st
    except Exception as exc:
        return {"enabled": True, "error": str(exc), "alive": 0,
                "vip": vip_status(), "v8": v8_status()}


def proxy_pool_refresh(max_probe: int = 64) -> dict:
    pool = get_proxy_pool()
    base = {"enabled": bool(config.PROXY_POOL_ENABLED),
            "auto_solve": bool(config.PROXY_POOL_AUTO),
            "precheck": bool(config.PROXY_POOL_PRECHECK),
            "rotate_max": config.PROXY_POOL_ROTATE_MAX}
    if not pool:
        return {**base, "refreshed": False}
    try:
        pool.ensure()
        pool.refresh(max_probe=max_probe)
        st = pool.status()
        st["enabled"] = True
        st["refreshed"] = True
        st.update(base)
        return st
    except Exception as exc:
        return {**base, "refreshed": False, "error": str(exc)}


@dataclass
class Job:
    params: dict
    start_deadline: float
    started: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    result: Optional[object] = None
    cancelled: bool = False


def _busy_result(kind: str, reason: str):
    if kind == "clearance":
        from .clearance import ClearanceOutcome
        return ClearanceOutcome(status="busy", reason=reason)
    if kind.startswith("recaptcha"):
        from .engine import CaptchaResult
        return CaptchaResult(token=None, elapsed_time_seconds=0.0,
                             status="busy", reason=reason,
                             provider=kind)
    if kind == "hcaptcha":
        from .engine import CaptchaResult
        return CaptchaResult(token=None, elapsed_time_seconds=0.0,
                             status="busy", reason=reason, provider=kind)
    return TurnstileResult(turnstile_value=None, elapsed_time_seconds=0.0,
                           status="busy", reason=reason)


class _Worker(threading.Thread):

    def __init__(self, idx: int):
        super().__init__(daemon=True, name=f"elminyawe-worker-{idx}")
        self.idx = idx
        self._pw = None
        self._browser = None
        self._opts: Optional[tuple] = None
        self._launched_at = 0.0
        self._solves = 0
        with _STATES_LOCK:
            _STATES.append({
                "worker": idx,
                "browser": None,
                "healthy": False,
                "solves": 0,
                "last_error": None,
            })

    def _state(self) -> dict:
        with _STATES_LOCK:
            return _STATES[self.idx]

    def _mark(self, *, browser=None, healthy=None, error=None, solved=False):
        st = self._state()
        if browser is not None:
            st["browser"] = browser
        if healthy is not None:
            st["healthy"] = healthy
        if error is not None:
            st["last_error"] = error
        elif healthy is True:
            st["last_error"] = None
        if solved:
            self._solves += 1
            st["solves"] = self._solves

    def _drop_browser(self):
        close_browser(self._pw, self._browser)
        self._pw = self._browser = None
        self._opts = None

    def _ensure_browser(self, channel: str, headless: bool):
        eff_headless = bool(headless)
        if not eff_headless and not _ensure_xvfb_display():
            log.warning("worker %d: no Xvfb/DISPLAY available -> using headless fallback", self.idx)
            eff_headless = True
        opts = (channel or config.BROWSER_DEFAULT, eff_headless)
        now = time.time()
        recycle = (
            self._browser is not None
            and (self._solves >= config.RECYCLE_SOLVES
                 or now - self._launched_at >= config.RECYCLE_SECONDS)
        )
        if self._browser is None or opts != self._opts or recycle:
            if recycle:
                log.info("worker %d recycling browser (solves=%d, age=%.0fs)",
                         self.idx, self._solves, now - self._launched_at)
            self._drop_browser()
            last_exc = None
            for attempt in range(1, LAUNCH_RETRIES + 1):
                try:
                    self._pw, self._browser = launch_browser(opts[0], opts[1])
                    self._opts = opts
                    self._launched_at = time.time()
                    self._solves = 0
                    self._mark(
                        browser=f"{opts[0]}({'headed' if not opts[1] else 'headless'})",
                        healthy=True,
                        error=None,
                    )
                    return
                except Exception as exc:
                    last_exc = exc
                    low_exc = str(exc).lower()
                    if not opts[1] and any(k in low_exc for k in ("xserver", "cannot open display", "no x server")):
                        log.warning("worker %d headed launch hit XServer error -> retrying headless", self.idx)
                        opts = (opts[0], True)
                    self._mark(healthy=False, error=f"launch failed: {exc}")
                    log.warning("worker %d launch attempt %d/%d failed: %s",
                                self.idx, attempt, LAUNCH_RETRIES, exc)
                    time.sleep(LAUNCH_RETRY_DELAY)
            raise RuntimeError(f"browser launch failed after "
                               f"{LAUNCH_RETRIES} attempts: {last_exc}")

    def run(self):
        # Pre-warm this worker's browser immediately on pool start so /health
        # reports ready workers before the first request arrives.
        try:
            self._ensure_browser(config.BROWSER_DEFAULT, config.HEADLESS_DEFAULT)
        except Exception as exc:
            log.warning("worker %d boot warmup failed: %s", self.idx, exc)

        while True:
            job = _QUEUE.get()
            try:
                self._process(job)
            except Exception as exc:
                log.exception("worker %d crashed while processing", self.idx)
                try:
                    kind = (job.params or {}).get("kind", "solve")
                    job.result = TurnstileResult(
                        None, 0.0, "error", f"{type(exc).__name__}: {exc}") \
                        if kind != "clearance" else _busy_result("clearance",
                        f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass
                try:
                    job.done.set()
                except Exception:
                    pass

    def _process(self, job: Job):
        params = job.params or {}
        kind = params.get("kind", "solve")

        if job.cancelled:
            job.result = _busy_result(kind, "request abandoned (wait timeout)")
            job.done.set()
            return

        if time.monotonic() > job.start_deadline:
            job.result = _busy_result(
                kind, "Solver busy: all worker slots are in use, retry shortly")
            job.done.set()
            return

        job.started.set()
        t0 = time.time()
        deadline = t0 + config.SOLVE_HARD_LIMIT
        channel = params.get("channel") or config.BROWSER_DEFAULT
        headless = bool(params.get("headless", config.HEADLESS_DEFAULT))

        def _run_solve(p, solve_deadline=None):
            dl = solve_deadline or deadline
            eff_hl = bool((self._opts or (channel, headless))[1])
            if kind == "clearance":
                from .clearance import run_clearance
                return run_clearance(
                    self._browser,
                    url=p["url"],
                    wait=p.get("wait") or config.CLEARANCE_WAIT_DEFAULT,
                    proxy=p.get("proxy"),
                    useragent=p.get("useragent"),
                    headless=eff_hl,
                )
            if kind in ("recaptcha_v2", "recaptcha_v3", "recaptcha_enterprise"):
                from .recaptcha import run_v2, run_v3
                enterprise = kind == "recaptcha_enterprise"
                if kind == "recaptcha_v2":
                    return run_v2(
                        self._browser, url=p["url"],
                        sitekey=p["sitekey"], enterprise=False,
                        proxy=p.get("proxy"), headless=eff_hl,
                        useragent=p.get("useragent"),
                        attempts=p.get("attempts"), deadline=dl)
                return run_v3(
                    self._browser, url=p["url"],
                    sitekey=p["sitekey"], action=p.get("action"),
                    enterprise=enterprise, proxy=p.get("proxy"),
                    headless=eff_hl, useragent=p.get("useragent"),
                    attempts=p.get("attempts"), deadline=dl)
            if kind == "hcaptcha":
                from .hcaptcha import run as run_hcaptcha
                return run_hcaptcha(
                    self._browser, url=p["url"],
                    sitekey=p["sitekey"],
                    proxy=p.get("proxy"), headless=eff_hl,
                    useragent=p.get("useragent"),
                    attempts=p.get("attempts"), deadline=dl)
            if (kind == "solve" and config.ENGINE == "pydoll"):
                from .pydoll_engine import solve_with_pydoll
                return solve_with_pydoll(
                    url=p["url"],
                    sitekey=p["sitekey"],
                    action=p.get("action"),
                    cdata=p.get("cdata"),
                    proxy=p.get("proxy"),
                    useragent=p.get("useragent"),
                    attempts=p.get("attempts"),
                    deadline=dl,
                )
            return solve_with(
                self._browser,
                url=p["url"],
                sitekey=p["sitekey"],
                action=p.get("action"),
                cdata=p.get("cdata"),
                proxy=p.get("proxy"),
                headless=eff_hl,
                useragent=p.get("useragent"),
                attempts=p.get("attempts"),
                channel=channel,
                deadline=dl,
            )

        explicit = bool(str(params.get("proxy") or "").strip())
        _vips = list(config.PROXY_VIP_LIST)
        auto = (not explicit and config.PROXY_POOL_AUTO
                and (_vips or config.PROXY_POOL_ENABLED))
        rotate_budget = (1 if kind == "clearance"
                         else config.PROXY_POOL_ROTATE_MAX + len(_vips))

        if kind == "solve" and config.V8_ENABLED and time.time() < deadline:
            v8_res, v8_switch = _v8_fast_layer(params, deadline,
                                               auto=auto, explicit=explicit)
            if v8_switch:
                auto = True
                explicit = False
                params = dict(params)
                params.pop("proxy", None)
                rotate_budget = (config.PROXY_POOL_ROTATE_MAX
                                 + len(list(config.PROXY_VIP_LIST)))
                log.info("worker %d continues on the auto cascade after the "
                         "explicit proxy was classified dead", self.idx)
            if v8_res is not None and v8_res.status == "success":
                self._mark(solved=True)
                log.info("worker %d V8 browserless solve succeeded in %.1fs",
                         self.idx, v8_res.elapsed_time_seconds)
                job.result = v8_res
                job.done.set()
                return

        attempt = 0
        leased = None
        try:
            while True:
                self._ensure_browser(channel, headless)

                if auto and attempt < rotate_budget:
                    lease = _lease_auto(attempt)
                    params = dict(params)
                    if lease and lease.get("proxy"):
                        params["proxy"] = lease["proxy"]
                        leased = lease
                        log.info("worker %d auto lease %s via %s "
                                 "(attempt %d/%d)", self.idx,
                                 lease["proxy"], lease.get("source", "?"),
                                 attempt + 1, rotate_budget)
                    else:
                        params["proxy"] = None
                        leased = None
                        if attempt == 0:
                            log.info("worker %d no VIP/pool proxy available "
                                     "-> solving direct", self.idx)

                attempt_t0 = time.time()
                try:
                    attempts_left = max(1, rotate_budget - attempt)
                    if auto and attempts_left > 1:
                        remaining = deadline - time.time()
                        per_attempt = (remaining - 20.0) / attempts_left
                        attempt_deadline = min(
                            deadline, time.time() + max(30.0, per_attempt))
                    else:
                        attempt_deadline = deadline
                    job.result = _run_solve(params, attempt_deadline)
                except Exception as exc:
                    self._mark(healthy=False,
                               error=f"{type(exc).__name__}: {exc}")
                    try:
                        self._drop_browser()
                    except Exception:
                        pass
                    if kind == "clearance":
                        from .clearance import ClearanceOutcome
                        job.result = ClearanceOutcome(
                            status="error", url=params.get("url"),
                            reason=f"{type(exc).__name__}: {exc}",
                            elapsed=time.time() - t0)
                    else:
                        job.result = TurnstileResult(
                            None, round(time.time() - t0, 3), "error",
                            f"{type(exc).__name__}: {exc}")
                else:
                    self._mark(solved=True)

                ok = _artifact_ok(kind, job.result)
                attempt_elapsed = time.time() - attempt_t0

                # v4.5.2: dead explicit proxy fallback works even when V8 is OFF
                if not ok and explicit and config.PROXY_FALLBACK and not leased:
                    reason = getattr(job.result, "reason", "") or ""
                    if _is_dead_explicit_error(reason, attempt_elapsed):
                        log.info(
                            "worker %d explicit proxy failed fast (%.1fs: %s) -> "
                            "ELMINYAWE_PROXY_FALLBACK switching to auto cascade",
                            self.idx, attempt_elapsed, reason[:80],
                        )
                        explicit = False
                        auto = bool(config.PROXY_POOL_AUTO and (_vips or config.PROXY_POOL_ENABLED))
                        params = dict(params)
                        params.pop("proxy", None)
                        rotate_budget = config.PROXY_POOL_ROTATE_MAX + len(_vips)
                        if auto and (deadline - time.time()) >= 25.0:
                            continue

                if leased and leased.get("proxy"):
                    _elapsed = round(attempt_elapsed, 2)
                    if leased.get("source") == "pool":
                        _release_proxy(leased["proxy"], ok, elapsed=_elapsed)
                    else:
                        _vip_feedback(ok, leased["proxy"], _elapsed)
                    leased = None
                    if ok:
                        break
                else:
                    break
                if ok:
                    break

                attempt += 1
                if attempt >= rotate_budget:
                    break
                remaining = deadline - time.time()
                if remaining < 25.0:
                    log.info("worker %d rotation stopped: %.0fs left "
                             "before the hard deadline", self.idx, remaining)
                    break
                pl = get_proxy_pool()
                if pl:
                    try:
                        with pl._lock:
                            pl._stats["rotations"] = \
                                int(pl._stats.get("rotations", 0)) + 1
                    except Exception:
                        pass
                log.info("worker %d solve failed through %s -> rotating to "
                         "the next pool proxy (attempt %d/%d)", self.idx,
                         params.get("proxy"), attempt + 1, rotate_budget)
        except Exception as exc:
            self._mark(healthy=False, error=f"{type(exc).__name__}: {exc}")
            try:
                self._drop_browser()
            except Exception:
                pass
            if kind == "clearance":
                from .clearance import ClearanceOutcome
                job.result = ClearanceOutcome(
                    status="error", url=params.get("url"),
                    reason=f"{type(exc).__name__}: {exc}",
                    elapsed=time.time() - t0)
            else:
                job.result = TurnstileResult(
                    None, round(time.time() - t0, 3), "error",
                    f"{type(exc).__name__}: {exc}")
            if leased and leased.get("proxy"):
                _release_proxy(leased["proxy"], False)
        job.done.set()


def start_pool() -> None:
    global _STARTED
    with _START_LOCK:
        if _STARTED:
            return
        for i in range(config.MAX_CONCURRENT):
            _Worker(i).start()
        _STARTED = True
        log.info("browser pool ready: %d worker(s), channel=%s, headless=%s",
                 config.MAX_CONCURRENT, config.BROWSER_DEFAULT,
                 config.HEADLESS_DEFAULT)


def submit(params: dict, wait_timeout: float) -> Job:
    start_pool()
    job = Job(params=params, start_deadline=time.monotonic() + max(0.0, wait_timeout))
    queued_before = _QUEUE.qsize()
    _QUEUE.put(job)
    if queued_before:
        log.info("job queued behind %d waiting solve(s) (slots busy)",
                 queued_before)
    return job


def status() -> dict:
    with _STATES_LOCK:
        workers = [dict(s) for s in _STATES]
    ready = sum(1 for w in workers if w.get("healthy"))
    last_error = None
    for w in workers:
        if w.get("last_error"):
            last_error = f"worker {w['worker']}: {w['last_error']}"
            break
    return {
        "workers": len(workers),
        "ready": ready,
        "queued": _QUEUE.qsize(),
        "recycle_solves": config.RECYCLE_SOLVES,
        "recycle_seconds": config.RECYCLE_SECONDS,
        "last_error": last_error,
        "detail": workers,
    }
