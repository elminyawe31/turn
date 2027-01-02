#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
 ELMINYAWE Smart Free Proxy Pool  v3  — anti-burn lease engine, 100% free
================================================================================
A zero-cost, long-term proxy layer. v3 keeps the v2 anti-burn engine and adds
the two production lessons from the Railway "Network abuse" incident:

  AUTO-PURGE (v3):
    - burned proxies (2+ consecutive real-solve failures, or a collapsed
      score) are DELETED from the working pool immediately, not just rested;
    - lifetime-exhausted proxies are retired out of the working list and
      parked in the dead cache so a later re-probe can re-certify them
      (a fresh successful probe resets their lifetime budget);
    - the "alive" number therefore never lies: status() also reports the
      truly "usable" count (not leased, not resting, not exhausted).

  SLOW HARVEST (v3 — PaaS-safe):
    - probe concurrency dropped to 4 (was 16) with jittered 2-5s pauses
      between chunks, so a harvest looks like a trickle, not a scan;
    - a harvest never starts more often than harvest_min_interval (240s)
      and never more than max_harvests_per_hour (15) times per hour;
    - an empty harvest doubles its own backoff (up to 15 min) — a dying
      source list can no longer turn the box into a probing machine.

  ANTI-BURN ENGINE (v2 core, unchanged in spirit):
    1) Lease model      : acquire() leases a proxy exclusively; a leased proxy
                          is never handed to another solve until release().
    2) Rest cooldown    : after EVERY use the proxy rests (60s after success,
                          240s+ after failure, exponential per consecutive fail).
    3) Pressure window  : hard cap of N uses per M minutes per proxy (3/10min).
                          Extra demands rotate to other proxies, not the same one.
    4) Lifetime budget  : after N total uses a proxy retires for a long rest and
                          a fresh probe before it may serve again.
    5) Spread rotation  : round-robin across the WHOLE usable pool (never the
                          same top-3), so no single IP gets hammered.
    6) Gentle sweeps    : background re-verification never touches leased or
                          resting proxies; failures get exponential dead-TTLs
                          (10min -> 20min -> 40min ... capped 1h).
    7) Learning loop    : real solve results (success/failure + elapsed) update
                          each proxy's score; winners float up and live longer.
    8) Auto-purge (v3)  : burned/exhausted/dead entries leave the working pool
                          automatically; zombies can no longer inflate "alive".

  Harvesting is unchanged in spirit (v1):
    - 12 free auto-updated sources (GitHub lists + public APIs)
    - two-stage probe: exit-IP classification (ip-api) + real HTTPS CONNECT
      test through Cloudflare's challenge edge (what the browser actually needs)
    - profiles: "solver" (default; keeps fast datacenter IPs) and
      "strict" (ISP-only, rejects hosting/public-proxy IPs — for flows behind
      strict WAFs such as signup/OTP)
    - JSON state persistence: restarts keep the verified pool and the scores.

  Public API (backward compatible with v1 + new lease helpers):
    pool = get_pool()                     # singleton, env-configurable
    pool.ensure()                         # lazy-start background maintenance
    item = pool.acquire(exclude=seen)     # lease {"proxy": "http://ip:port"} | None
    pool.release(item["proxy"], True)     # return from lease + feedback (preferred)
    pool.report(item["proxy"], success)   # alias of release() (v1 compat)
    pool.status()                         # dict for a /proxypool endpoint
    pool.refresh(max_probe=60)            # manual top-up (admin endpoint)

  CLI (standalone live test, no server needed):
    python proxy_pool.py --probe 60 --timeout 4.0
    python proxy_pool.py --status
    python proxy_pool.py --watch 30       # re-harvest every 30s forever

  Environment variables:
    PROXY_POOL_PROFILE       solver | strict            (default solver)
    PROXY_POOL_TARGET        hot-pool size              (default 8)
    PROXY_POOL_STATE         state json path            (default ./proxy_pool_state.json)
    PROXY_POOL_COOLDOWN_OK   rest after a good use (s)  (default 60)
    PROXY_POOL_COOLDOWN_FAIL rest after a failed use (s) (default 240, x1.7/fail)
    PROXY_POOL_WINDOW        pressure window (s)        (default 600)
    PROXY_POOL_MAX_USES_WINDOW  uses allowed per window (default 3)
    PROXY_POOL_MAX_USES_TOTAL   lifetime uses before retirement (default 15)
    PROXY_POOL_LEASE_TTL     lease auto-expiry (s)      (default 150)
    PROXY_POOL_MAX_PROBE     candidates probed per harvest (default 24)
    PROXY_POOL_HARVEST_CONCURRENCY  parallel probes per chunk (default 4)
    PROXY_POOL_HARVEST_MIN_INTERVAL  min seconds between harvests (default 240)
    PROXY_POOL_MAX_HARVESTS_PER_HOUR  hourly harvest cap (default 15)
    PROXY_POOL_BLOCKED_CC    comma CCs hard-rejected    (default: none for solver,
                             full blocklist for strict)
    PROXY_POOL_SOURCES       extra source URLs (comma separated, appended)

  Dependencies: requests  (pysocks optional, enables socks4/socks5 candidates)
================================================================================
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import requests
except ImportError:  # pragma: no cover
    raise SystemExit("proxy_pool.py needs: pip install requests")

# ------------------------------------------------------------------ sources
# Free, auto-refreshed public lists (raw.githubusercontent / public APIs).
# monosans JSON is the most valuable one: it embeds ASN org + geolocation,
# so candidates arrive pre-classified before any probing.

SOURCES: list = [
    ("monosans_json", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies.json", "json"),
    ("monosans_http", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt", "text"),
    ("monosans_socks5", "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt", "text"),
    ("proxifly_http", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt", "text"),
    ("proxifly_https", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/https/data.txt", "text"),
    ("proxifly_socks5", "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/socks5/data.txt", "text"),
    ("thespeedx_http", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt", "text"),
    ("thespeedx_socks5", "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt", "text"),
    ("hideip_http", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http.txt", "text"),
    ("hideip_https", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/https.txt", "text"),
    ("hideip_socks5", "https://raw.githubusercontent.com/zloi-user/hideip.me/main/socks5.txt", "text"),
    ("iplocate_http", "https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/http.txt", "text"),
    ("roosterkid_https", "https://raw.githubusercontent.com/roosterkid/openproxylist/main/HTTPS_RAW.txt", "text"),
    ("proxyscrape_http", "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=ipport&format=text", "text"),
]

# ASN organizations that mark an IP as datacenter/hosting (used for scoring
# in the "solver" profile and for hard rejection in the "strict" profile).
CLOUD_ASN_KEYWORDS: tuple = (
    "amazon", "aws", "google", "microsoft", "azure", "digitalocean",
    "hetzner", "ovh", "vultr", "linode", "akamai", "alibaba", "oracle",
    "cloudflare", "contabo", "scaleway", "choopa", "tencent", "m247",
    "leaseweb", "datacamp", "selectel", "colocrossing", "frantech",
    "hostinger", "ionos", "quadranet", "gcore", "interserver", "racknerd",
    "clouvider", "worldstream", "timeweb", "vdsina", "aeza", "melbikomas",
    "flokinet", "zomro", "firstbyte", "beget", "reg.ru", "ip-projects",
    "colobridge", "psychz", "sharktech", "hurricane", "zenlayer", "cogent",
    "vps", "hosting", "datacenter", "data center", "server", "cloud",
    "nordvpn", "mullvad", "surfshark", "expressvpn", "cyberghost", "windscribe",
)

# Countries rejected outright by strict WAFs on some signup flows (kept for
# the "strict" profile; the "solver" profile only deprioritizes CN).
STRICT_BLOCKED_COUNTRIES: set = {
    "RU", "BY", "IR", "KP", "SY", "CU", "AF", "MM", "VE", "YE",
    "SD", "SS", "LY", "SO", "CF", "CD", "IQ", "ZW", "CN",
}
STRICT_ASN_TERMS: tuple = ("abkhaz", "crimea", "donetsk", "lugansk")

TRACE_URL = "https://challenges.cloudflare.com/cdn-cgi/trace"
IPAPI_URL = ("http://ip-api.com/json?fields=status,query,countryCode,"
             "isp,org,as,hosting,proxy")
#  v4.4.0 pre-use quick re-check target: deliberately the SAME host the
#  solve depends on (challenges.cloudflare.com) — a proxy that tunnels
#  Cloudflare fine but blocks gstatic would be wrongly evicted by a
#  generic 204 check (and vice versa). ONE tiny request, no body.
QUICKCHECK_URL = "https://challenges.cloudflare.com/cdn-cgi/trace"

SCORE_MAX = 140.0
SCORE_GOOD = 6.0          # score gain per real success
SCORE_BAD = 25.0          # score loss per real failure


def _has_pysocks() -> bool:
    try:
        import socks  # noqa: F401
        return True
    except ImportError:
        return False


def _proxy_host(proxy_url: str) -> str:
    raw = (proxy_url or "").split("://", 1)[-1]
    if "@" in raw:
        raw = raw.rsplit("@", 1)[-1]
    return raw.split(":", 1)[0].lower()


def _is_cloud_asn(asn_org: str) -> bool:
    low = (asn_org or "").lower()
    return any(k in low for k in CLOUD_ASN_KEYWORDS)


class FreeProxyPool:
    """Self-learning, anti-burn free proxy pool. Thread-safe, never blocks."""

    def __init__(
        self,
        profile: str = "solver",
        target_size: int = 8,
        state_file: str = None,
        max_probe: int = 24,
        probe_timeout: float = 4.0,
        maintain_interval: float = 90.0,
        sweep_interval: float = 600.0,
        reprobe_ttl: float = 900.0,
        cooldown_ok: float = 60.0,
        cooldown_fail: float = 240.0,
        window_seconds: float = 600.0,
        max_uses_per_window: int = 3,
        max_uses_total: int = 15,
        lease_ttl: float = 150.0,
        precheck_timeout: float = 4.0,
        harvest_concurrency: int = 4,
        harvest_min_interval: float = 240.0,
        max_harvests_per_hour: int = 15,
        refresh_min_interval: float = 60.0,
        extra_sources: list = None,
        blocked_cc: set = None,
    ):
        self.profile = (profile or "solver").lower()
        self.strict = self.profile == "strict"
        self.target_size = max(1, int(target_size))
        self.max_probe = max(4, int(max_probe))
        self.probe_timeout = float(probe_timeout)
        # --- slow-harvest knobs (v3): PaaS abuse-detector safe pacing ---
        self.harvest_concurrency = max(1, min(16, int(harvest_concurrency)))
        self.harvest_min_interval = max(30.0, float(harvest_min_interval))
        self.max_harvests_per_hour = max(1, int(max_harvests_per_hour))
        # manual /proxypool/refresh is ALSO paced: a monitoring script
        # hammering the endpoint was one of the Railway "Network abuse"
        # triggers (v3 fix) — this caps the blast radius of any client.
        self.refresh_min_interval = max(15.0, float(refresh_min_interval))
        self._last_harvest = 0.0
        self._last_refresh = 0.0
        self._harvest_times: list = []      # timestamps for the hourly cap
        self._harvest_backoff = 1.0         # multiplied on empty harvests
        self.maintain_interval = float(maintain_interval)
        self.sweep_interval = float(sweep_interval)
        self.reprobe_ttl = float(reprobe_ttl)
        # --- anti-burn knobs ---
        self.cooldown_ok = max(5.0, float(cooldown_ok))
        self.cooldown_fail = max(30.0, float(cooldown_fail))
        self.window_seconds = max(60.0, float(window_seconds))
        self.max_uses_per_window = max(1, int(max_uses_per_window))
        self.max_uses_total = max(1, int(max_uses_total))
        self.lease_ttl = max(15.0, float(lease_ttl))
        #  v4.4.0: pre-use quick re-check timeout (one short request)
        self.precheck_timeout = min(max(float(precheck_timeout), 1.5), 12.0)
        self.blocked_cc = {c.upper() for c in (
            blocked_cc or (STRICT_BLOCKED_COUNTRIES if self.strict else set()))}
        if self.strict:
            self.blocked_cc |= STRICT_BLOCKED_COUNTRIES

        self.sources = list(SOURCES)
        for u in (extra_sources or []):
            u = (u or "").strip()
            if u:
                self.sources.append((f"custom{len(self.sources)}", u, "text"))

        self.state_file = state_file or os.getenv(
            "PROXY_POOL_STATE", "proxy_pool_state.json")

        self._lock = threading.RLock()
        self._working: list = []           # scored, sorted best-first
        self._blacklist: set = set()       # permanent (bad country/abuse)
        self._dead: dict = {}              # proxy -> until_ts (temp)
        self._dead_streak: dict = {}       # proxy -> consecutive probe failures
        self._cand_cache: list = []
        self._cand_cache_at = 0.0
        self._stats = {"harvests": 0, "probed": 0, "alive": 0,
                       "reported_ok": 0, "reported_fail": 0,
                       "leases": 0, "purged": 0, "harvest_skips": 0,
                       "quick_checks": 0, "quick_check_dead": 0,
                       "rotations": 0}
        self._stop = threading.Event()
        self._thread = None
        self._start_lock = threading.Lock()
        self._last_sweep = 0.0
        self._last_save = 0.0
        self._dirty = False
        self._rr = 0
        self._load()

    # ------------------------------------------------------------ persistence
    def _load(self):
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            now = time.time()
            if data.get("profile") == self.profile:
                kept = []
                for w in (data.get("working") or [])[:96]:
                    if not isinstance(w, dict) or not w.get("proxy"):
                        continue
                    if now - float(w.get("verified_at") or 0) > 3600:
                        continue
                    w.pop("in_use", None)          # never persist lease state
                    kept.append(w)
                self._working = kept
                self._blacklist = set(data.get("blacklist") or [])
                self._dead = {k: v for k, v in
                              (data.get("dead") or {}).items() if v > now}
                st = data.get("stats")
                if isinstance(st, dict):
                    self._stats.update(st)
        except Exception:
            pass

    def _persist(self, force: bool = False):
        """Flush pool state to disk. Throttled writes; mutations mark the pool
        dirty so nothing learned is lost for more than a few seconds."""
        now = time.time()
        if not force and (not self._dirty or now - self._last_save < 5.0):
            return
        self._last_save = now
        self._dirty = False
        try:
            tmp = f"{self.state_file}.tmp.{os.getpid()}"
            with self._lock:
                # lease state is runtime-only: never persist in_use flags
                persistable = []
                for w in self._working[:96]:
                    w = dict(w)
                    w["in_use"] = False
                    persistable.append(w)
                snap = {
                    "version": 4,
                    "profile": self.profile,
                    "saved_at": now,
                    "working": persistable,
                    "blacklist": sorted(self._blacklist)[:2000],
                    "dead": {k: v for k, v in self._dead.items() if v > now},
                    "stats": dict(self._stats),
                }
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False)
            os.replace(tmp, self.state_file)
        except Exception:
            pass

    # ------------------------------------------------------------ candidates
    def fetch_candidates(self, max_per_source: int = 150,
                         force: bool = False) -> list:
        """Pull raw candidate lists from all sources (cached 30 minutes)."""
        now = time.time()
        with self._lock:
            if not force and self._cand_cache and \
                    (now - self._cand_cache_at) < 1800:
                return list(self._cand_cache)

        socks_ok = _has_pysocks()
        seen: set = set()
        items: list = []

        def _dl(src):
            name, url, kind = src
            try:
                r = requests.get(url, timeout=10)
                if r.status_code != 200:
                    return name, None
                return name, (r.json() if kind == "json" else r.text)
            except Exception:
                return name, None

        # v3: download sources 3-at-a-time (was 6) — even the source fetch
        # is a trickle, not a burst of parallel hits to raw.githubusercontent
        with ThreadPoolExecutor(max_workers=3) as ex:
            results = list(ex.map(_dl, self.sources))

        for name, data in results:
            if not data:
                continue
            if isinstance(data, list):  # monosans JSON (has ASN + geo)
                for x in data:
                    proto = (x.get("protocol") or "").lower()
                    if proto not in ("http", "https", "socks5"):
                        continue
                    if proto == "socks5" and not socks_ok:
                        continue
                    host, port = x.get("host"), x.get("port")
                    if not host or not port:
                        continue
                    p = f"{'socks5h' if proto == 'socks5' else 'http'}://{host}:{port}"
                    if p in seen:
                        continue
                    seen.add(p)
                    org = ((x.get("asn") or {})
                           .get("autonomous_system_organization") or "")
                    cc = (((x.get("geolocation") or {}).get("country") or {})
                          .get("iso_code") or "?").upper()
                    items.append({"proxy": p, "cc": cc, "asn": org,
                                  "is_cloud": _is_cloud_asn(org),
                                  "source": name})
            elif isinstance(data, str):
                cnt = 0
                for line in data.splitlines():
                    line = line.strip()
                    if not line or ":" not in line or "/" in line:
                        continue
                    if "://" not in line:
                        line = "http://" + line
                    elif line.startswith(("socks4://", "socks5://")):
                        if not socks_ok:
                            continue
                        if line.startswith("socks5://"):
                            line = "socks5h://" + line.split("://", 1)[1]
                    #  v4.4.0 precision: text sources often append garbage
                    #  after the port ("ip:port:Country"). Keep ONLY
#                     scheme://host:numeric-port; anything else is waste.
                    try:
                        scheme, _, rest = line.partition("://")
                        hostport = rest.split("@", 1)[-1]
                        host, port = hostport.rsplit(":", 1)[0], \
                            hostport.rsplit(":", 1)[1]
                        if not host or not port.isdigit() or \
                                not (1 <= int(port) <= 65535):
                            continue
                    except (ValueError, IndexError):
                        continue
                    line = f"{scheme}://{host}:{port}"
                    if line in seen:
                        continue
                    seen.add(line)
                    items.append({"proxy": line, "cc": "?", "asn": "",
                                  "is_cloud": False, "source": name})
                    cnt += 1
                    if cnt >= max_per_source:
                        break

        # host diversity first so one hot host doesn't dominate the pool
        seen_hosts, primary, secondary = set(), [], []
        for it in items:
            h = _proxy_host(it["proxy"])
            (primary if h and h not in seen_hosts else secondary).append(it)
            if h:
                seen_hosts.add(h)
        merged = primary + secondary
        random.shuffle(merged)
        with self._lock:
            self._cand_cache = merged[:4000]
            self._cand_cache_at = now
        return list(self._cand_cache)

    # ------------------------------------------------------------ probing
    def _probe(self, item: dict, timeout: float = None):
        """Two-stage probe THROUGH the candidate itself. Returns meta or None."""
        p = item["proxy"]
        to = min(max(float(timeout or self.probe_timeout), 2.5), 8.0)
        t0 = time.time()
        sess = requests.Session()
        sess.trust_env = False
        sess.proxies.update({"http": p, "https": p})
        try:
            # Stage A: classification (plain HTTP — fast, exit IP + ISP type).
            #  v4.4.0 precision: BEST-EFFORT. Free lists contain proxies that
            #  tunnel HTTPS fine but block plain-HTTP CONNECT targets (or
            #  ip-api itself is unreachable through them) — those are still
            #  perfectly usable by the browser, so a Stage A failure now
            #  falls back to the candidate's source metadata instead of
            #  rejecting a live proxy.
            cc, asn, as_str, hosting, public, exit_ip = \
                (item.get("cc") or "?"), (item.get("asn") or ""), "", \
                bool(item.get("is_cloud")), False, ""
            try:
                r = sess.get(IPAPI_URL, timeout=to)
                if r.status_code == 200:
                    mj = r.json() or {}
                    if mj.get("status") == "success" and mj.get("query"):
                        cc = (mj.get("countryCode") or cc).upper()
                        asn = mj.get("isp") or mj.get("org") or asn
                        as_str = mj.get("as") or ""
                        hosting = bool(mj.get("hosting")) or \
                            _is_cloud_asn(asn) or _is_cloud_asn(as_str)
                        public = bool(mj.get("proxy"))
                        exit_ip = mj["query"]
            except Exception:
                pass  # Stage A optional — Stage B below decides

            # strict profile: hard requirements, no datacenter at all
            if self.strict:
                if cc in self.blocked_cc or hosting or public \
                        or any(t in asn.lower() for t in STRICT_ASN_TERMS):
                    return None

            # Stage B: TLS/CONNECT through the proxy — the browser needs this
            trace = {}
            try:
                r2 = sess.get(TRACE_URL, timeout=to)
                if r2.status_code == 200:
                    for line in r2.text.splitlines():
                        if "=" in line:
                            k, _, v = line.partition("=")
                            trace[k.strip()] = v.strip()
            except Exception:
                trace = {}
            if not trace:
                try:
                    r2 = sess.get("https://www.cloudflare.com/cdn-cgi/trace",
                                  timeout=to)
                    if r2.status_code == 200:
                        for line in r2.text.splitlines():
                            if "=" in line:
                                k, _, v = line.partition("=")
                                trace[k.strip()] = v.strip()
                except Exception:
                    trace = {}
            if not trace.get("ip"):
                return None  # the browser NEEDS working HTTPS CONNECT
            if trace.get("ip") and exit_ip and trace["ip"] != exit_ip:
                exit_ip = trace["ip"]  # chained proxy — trust the exit IP
            elif not exit_ip:
                exit_ip = trace.get("ip")

            latency = round(time.time() - t0, 2)
            score = self._base_score(latency, cc, hosting, public)
            return {
                "proxy": p, "latency": latency, "cc": cc,
                "asn": (asn or as_str or item.get("source") or "")[:80],
                "exit_ip": exit_ip, "colo": trace.get("colo", ""),
                "hosting": hosting, "public_proxy": public,
                "https_ok": True, "verified_at": time.time(),
                "successes": 0, "failures": 0, "fail_streak": 0,
                "uses_total": 0, "win_uses": 0, "win_start": 0.0,
                "last_used": 0.0, "cooldown_until": 0.0,
                "in_use": False, "lease_ts": 0.0,
                "score": score,
                "source": item.get("source", ""),
            }
        except Exception:
            return None

    def _base_score(self, latency: float, cc: str,
                    hosting: bool, public: bool) -> float:
        s = 60.0
        if hosting:
            s -= 20.0
        if public:
            s -= 8.0
        if (cc or "").upper() == "CN":
            s -= 30.0
        if latency < 1.0:
            s += 18.0
        elif latency < 2.5:
            s += 8.0
        elif latency > 4.5:
            s -= 15.0
        return s

    def _add_working(self, res: dict, cap: int = 96):
        if not res:
            return
        host = _proxy_host(res["proxy"])
        with self._lock:
            self._dead.pop(res["proxy"], None)
            self._dead_streak.pop(res["proxy"], None)
            prev = next((w for w in self._working
                         if w.get("proxy") == res["proxy"]), None)
            if prev:  # keep learned history across re-probes
                for k in ("successes", "failures", "fail_streak",
                          "last_used"):
                    res[k] = prev.get(k, res.get(k, 0))
                res["score"] = float(prev.get("score", res["score"]))
            else:
                # v3 fix: a FRESH successful probe re-certifies the proxy —
                # its lifetime budget restarts. Previously uses_total was
                # preserved across re-probes, so lifetime-exhausted proxies
                # stayed over budget forever while still inflating "alive".
                res["uses_total"] = 0
                res["win_uses"] = 0
                res["win_start"] = time.time()
            self._working = [
                w for w in self._working
                if w.get("proxy") != res["proxy"]
                and _proxy_host(w.get("proxy")) != host
                and (not res.get("exit_ip")
                     or w.get("exit_ip") != res.get("exit_ip"))
            ]
            self._working.append(res)
            self._working.sort(key=lambda w: -float(w.get("score", 0)))
            if len(self._working) > cap:
                self._working = self._working[:cap]
            self._stats["alive"] = len(self._working)
            self._dirty = True

    # ------------------------------------------------------------ harvest pacing (v3)
    def _effective_min_interval(self) -> float:
        """min interval between harvests, stretched by the empty-harvest
        backoff but capped at 15 minutes so the pool stays usable."""
        try:
            return float(min(self.harvest_min_interval * self._harvest_backoff,
                             900.0))
        except Exception:
            return self.harvest_min_interval

    def _harvest_allowed(self, manual: bool = False) -> tuple:
        """v3 pacing gate. Returns (allowed, reason, retry_in_s).

        Enforces (docstring promises that were previously DEAD CODE):
          - never more often than harvest_min_interval (x backoff)
          - never more than max_harvests_per_hour per rolling hour
          - manual /proxypool/refresh has its own shorter min interval so
            a client loop cannot turn the box into a probing machine
        """
        now = time.time()
        with self._lock:
            # prune the rolling-hour window
            self._harvest_times = [t for t in self._harvest_times
                                   if now - t < 3600.0]
            last_any = max(self._last_harvest, self._last_refresh)
            if manual:
                wait = self.refresh_min_interval - (now - last_any)
            else:
                wait = self._effective_min_interval() - (now - self._last_harvest)
            if wait > 0:
                return (False, "min_interval", round(wait, 1))
            if not manual and len(self._harvest_times) >= self.max_harvests_per_hour:
                oldest = min(self._harvest_times) if self._harvest_times else now
                return (False, "hourly_cap", round(3600.0 - (now - oldest), 1))
            return (True, "", 0.0)

    def _harvest_mark(self, manual: bool = False):
        now = time.time()
        with self._lock:
            self._last_harvest = now
            self._last_refresh = max(self._last_refresh, now) if manual \
                else self._last_refresh
            if not manual:
                self._harvest_times.append(now)
                self._harvest_times = [t for t in self._harvest_times
                                       if now - t < 3600.0]

    def _dead_ttl(self, proxy_url: str) -> float:
        """Exponential dead-TTL: 10min -> 20min -> 40min ... capped at 1h."""
        streak = 0
        with self._lock:
            streak = int(self._dead_streak.get(proxy_url, 0)) + 1
            self._dead_streak[proxy_url] = streak
        return float(min(600.0 * (2 ** max(0, streak - 1)), 3600.0))

    def _expire_leases(self, now: float):
        """Auto-release leases whose owner vanished (safety valve)."""
        with self._lock:
            for w in self._working:
                if w.get("in_use") and \
                        (now - float(w.get("lease_ts") or 0)) > self.lease_ttl:
                    w["in_use"] = False

    # ------------------------------------------------------------ auto-purge
    def _purge(self) -> int:
        """v3 auto-purge: DELETE burned / exhausted / dead proxies from the
        working pool instead of letting them pile up as zombies.

        Criteria (any one):
          - lifetime budget spent          -> dead cache (re-probe later)
          - dead-cached (recently failed probes)
          - burned by real solves          -> score < 15 with a failed streak
        Returns the number of removed entries."""
        now = time.time()
        with self._lock:
            keep = []
            removed = 0
            for w in self._working:
                p = w.get("proxy")
                exhausted = int(w.get("uses_total") or 0) >= self.max_uses_total
                dead = self._dead.get(p, 0) > now
                burned = (float(w.get("score") or 0) < 15.0
                          and int(w.get("fail_streak") or 0) >= 1)
                if w.get("in_use"):
                    keep.append(w)          # never drop a live lease
                    continue
                if exhausted or dead or burned:
                    if exhausted or burned:
                        # park it for a later re-probe instead of forgetting:
                        # the next successful probe re-certifies it (fresh budget)
                        self._dead[p] = max(self._dead.get(p, 0), now + 300.0)
                    removed += 1
                    self._dirty = True
                    continue
                keep.append(w)
            if removed:
                self._working = keep
                self._stats["alive"] = len(keep)
                self._stats["purged"] = int(self._stats.get("purged", 0)) + removed
            # keep the dead cache bounded: drop expired, cap at 4000 entries
            if len(self._dead) > 4000:
                freshest = sorted(self._dead.items(),
                                  key=lambda kv: -kv[1])[:4000]
                self._dead = dict(freshest)
            # v4.4.0 long-run hygiene: the dead-STREAK map only matters for
            # proxies currently inside the dead cache — prune every other
            # key so a pool running for weeks cannot grow without bound
            if len(self._dead_streak) > len(self._dead) + 512:
                live = set(self._dead)
                self._dead_streak = {k: v for k, v in
                                     self._dead_streak.items() if k in live}
            return removed

    # ------------------------------------------------------------ harvest
    def _harvest(self, max_probe: int = None, manual: bool = False,
                 force: bool = False) -> int:
        """One paced harvest round. v3: gated by the slow-harvest rules
        (min interval + hourly cap + empty-backoff), probe chunks run at
        harvest_concurrency (4) with jittered 2-5s pauses so the outbound
        pattern is a trickle, never a scan.
        force=True (manual rounds only) bypasses the pacing gate.
        Returns the number of new alive proxies, or -1 when the pacing
        gate skipped the round (nothing was probed)."""
        ok, reason, retry_in = ((True, "", 0.0) if (force and manual)
                                else self._harvest_allowed(manual=manual))
        if not ok:
            with self._lock:
                self._stats["harvest_skips"] += 1
            return -1
        self._harvest_mark(manual=manual)
        budget = max_probe or self.max_probe
        now = time.time()
        with self._lock:
            have = {w.get("proxy") for w in self._working}
            hosts = {_proxy_host(w.get("proxy")) for w in self._working}
            dead = dict(self._dead)
            bl = set(self._blacklist)
        cands = []
        for c in self.fetch_candidates():
            p = c.get("proxy")
            if p in have or p in bl or p in dead:
                continue
            if _proxy_host(p) in hosts:
                continue
            if self.strict and (
                    (c.get("cc") or "?").upper() in self.blocked_cc
                    or any(t in (c.get("asn") or "").lower()
                           for t in STRICT_ASN_TERMS)):
                continue
            cands.append(c)
        random.shuffle(cands)
        cands = cands[:budget]
        found = 0
        # v3: chunk width = harvest_concurrency (4) — NOT 16 parallel
        # probes; plus a jittered pause between chunks (PaaS-safe trickle)
        step = max(1, self.harvest_concurrency)
        for start in range(0, len(cands), step):
            chunk = cands[start:start + step]
            with ThreadPoolExecutor(max_workers=len(chunk)) as ex:
                futs = {ex.submit(self._probe, c): c for c in chunk}
                for fut in as_completed(futs):
                    with self._lock:
                        self._stats["probed"] += 1
                    try:
                        res = fut.result()
                    except Exception:
                        res = None
                    if res:
                        self._add_working(res)
                        found += 1
                    else:
                        p = futs[fut]["proxy"]
                        with self._lock:
                            self._dead[p] = now + self._dead_ttl(p)
            if found >= max(4, self.target_size):
                break
            if start + step < len(cands):
                time.sleep(random.uniform(2.0, 5.0))
        if found == 0:
            # empty harvest -> stretch the next one (backoff capped 15 min)
            with self._lock:
                self._harvest_backoff = min(self._harvest_backoff * 2.0, 4.0)
        else:
            with self._lock:
                self._harvest_backoff = 1.0
        with self._lock:
            self._stats["harvests"] += 1
            self._stats["alive"] = len(self._working)
        self._purge()          # v3: drop anything this round burned
        self._persist()
        return found

    def _sweep(self, limit: int = 14):
        """Re-verify hottest entries; NEVER probes leased or resting proxies."""
        now = time.time()
        with self._lock:
            cur = [
                w for w in self._working
                if w.get("proxy")
                and not w.get("in_use")
                and float(w.get("cooldown_until") or 0) <= now
            ]
        if not cur:
            return
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(cur)))) as ex:
            futs = {ex.submit(self._probe, w): w for w in cur[:limit]}
            for fut in as_completed(futs):
                orig = futs[fut]
                try:
                    res = fut.result()
                except Exception:
                    res = None
                if res:
                    self._add_working(res)
                else:
                    with self._lock:
                        self._working = [
                            w for w in self._working
                            if w.get("proxy") != orig.get("proxy")]
                        ttl = self._dead_ttl(orig.get("proxy"))
                        self._dead[orig.get("proxy")] = time.time() + ttl
                        self._stats["alive"] = len(self._working)
                    self._dirty = True
        with self._lock:
            self._last_sweep = time.time()
        self._persist()

    # ------------------------------------------------------------ public API
    def ensure(self):
        """Lazy-start the background maintenance thread (safe to call often)."""
        if self._thread and self._thread.is_alive():
            return
        with self._start_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()

            def _loop():
                try:
                    with self._lock:
                        n = len(self._working)
                    if n < self.target_size:
                        self._harvest()
                except Exception:
                    pass
                while not self._stop.is_set():
                    try:
                        self._expire_leases(time.time())
                        # v3: AUTO-PURGE every maintenance cycle — burned /
                        # exhausted / dead-cached proxies LEAVE the working
                        # pool automatically (they used to pile up as zombies)
                        self._purge()
                        with self._lock:
                            n = len(self._working)
                        if n < self.target_size:
                            self._harvest()
                        elif time.time() - self._last_sweep \
                                > self.sweep_interval:
                            self._sweep()
                        else:
                            with self._lock:
                                stale = [
                                    w for w in self._working
                                    if not w.get("in_use")
                                    and time.time() - float(
                                        w.get("verified_at") or 0)
                                    > self.reprobe_ttl
                                    and float(w.get("cooldown_until") or 0)
                                    <= time.time()]
                            if stale:
                                self._sweep()
                        self._persist()
                    except Exception:
                        pass
                    self._stop.wait(self.maintain_interval)

            self._thread = threading.Thread(
                target=_loop, name="ProxyPoolHarvester", daemon=True)
            self._thread.start()

    def shutdown(self):
        self._stop.set()

    # ------------------------------------------------ lease engine (v2 core)
    def acquire(self, exclude: set = None, lease: bool = True):
        """Lease the best available proxy (dict) or None. Never blocks.

        Anti-burn guarantees:
          - a leased proxy is never re-leased until released (exclusive use)
          - proxies resting in cooldown are skipped while others exist
          - proxies over their pressure-window cap are skipped
          - rotation walks the WHOLE pool, not just the top few
        """
        excl = {e for e in (exclude or ()) if e}
        now = time.time()
        self._expire_leases(now)
        with self._lock:
            usable = [
                w for w in self._working
                if w.get("proxy") not in excl
                and w.get("proxy") not in self._blacklist
                and not (self._dead.get(w.get("proxy"), 0) > now)
                and not w.get("in_use")
                and float(w.get("cooldown_until") or 0) <= now
                and (int(w.get("uses_total") or 0) < self.max_uses_total)
            ]
            if not usable:
                return None
            # pressure-window filter: skip proxies that burned their budget
            fresh = []
            for w in usable:
                ws = float(w.get("win_start") or 0)
                if not ws or (now - ws) >= self.window_seconds:
                    w["win_start"] = now
                    w["win_uses"] = 0
                if int(w.get("win_uses") or 0) < self.max_uses_per_window:
                    fresh.append(w)
            pool_list = fresh or usable  # all over budget -> relax (rare)
            # spread rotation: walk the entire score-sorted list, one step
            # per acquire -> fair, deterministic, no proxy gets double-shares
            pool_list.sort(key=lambda w: -float(w.get("score", 0)))
            pick = pool_list[self._rr % len(pool_list)]
            self._rr += 1
            if lease:
                pick["in_use"] = True
                pick["lease_ts"] = now
                pick["uses_total"] = int(pick.get("uses_total") or 0) + 1
                pick["win_uses"] = int(pick.get("win_uses") or 0) + 1
                # window-budget exhaustion is enforced by the fresh-filter
                # above (and relaxed only when the whole pool is spent);
                # the short rest-cooldown stays owned by release().
                self._stats["leases"] += 1
                self._dirty = True
            return dict(pick)

    def release(self, proxy_url: str, success: bool,
                elapsed: float = None, reason: str = None):
        """Return a leased proxy + feed the learning loop. Preferred over
        report(); report() is kept as a v1-compatible alias."""
        if not proxy_url:
            return
        now = time.time()
        with self._lock:
            if success:
                self._stats["reported_ok"] += 1
            else:
                self._stats["reported_fail"] += 1
            entry = next((w for w in self._working
                          if w.get("proxy") == proxy_url), None)
            if entry:
                entry["in_use"] = False
                entry["last_used"] = now
                if success:
                    entry["fail_streak"] = 0
                    entry["successes"] = int(entry.get("successes", 0)) + 1
                    entry["score"] = min(
                        SCORE_MAX, float(entry.get("score", 60)) + SCORE_GOOD)
                    entry["verified_at"] = now
                    if elapsed:
                        try:
                            entry["last_solve_s"] = round(float(elapsed), 2)
                        except (TypeError, ValueError):
                            pass
                    entry["cooldown_until"] = max(
                        float(entry.get("cooldown_until") or 0),
                        now + self.cooldown_ok)
                else:
                    streak = int(entry.get("fail_streak", 0)) + 1
                    entry["fail_streak"] = streak
                    entry["failures"] = int(entry.get("failures", 0)) + 1
                    entry["score"] = float(entry.get("score", 60)) - SCORE_BAD
                    cd = self.cooldown_fail * (1.7 ** max(0, streak - 1))
                    # never SHORTEN an existing rest (window parking wins)
                    entry["cooldown_until"] = max(
                        float(entry.get("cooldown_until") or 0),
                        now + min(cd, 1800.0))
                    if entry["score"] < 5.0 or streak >= 3:
                        # v3 AUTO-DELETE: burned proxy leaves the working
                        # pool IMMEDIATELY (not just rested)
                        self._working = [
                            w for w in self._working
                            if w.get("proxy") != proxy_url]
                        self._stats["purged"] = \
                            int(self._stats.get("purged", 0)) + 1
                        self._dead[proxy_url] = now + self._dead_ttl(proxy_url)
                self._working.sort(key=lambda w: -float(w.get("score", 0)))
            else:
                # unknown proxy: give it a short cooldown in dead-cache
                self._dead.setdefault(
                    proxy_url, now + max(60.0, self.cooldown_ok))
            self._stats["alive"] = len(self._working)
            self._dirty = True
        self._persist()

    # v1-compatible alias
    def report(self, proxy_url: str, success: bool,
               elapsed: float = None, reason: str = None):
        self.release(proxy_url, success, elapsed=elapsed, reason=reason)

    # ------------------------------------------------------------ v4.4.0 pre-use re-check
    def quick_check(self, proxy_url: str, timeout: float = None) -> bool:
        """Fast pre-use liveness re-check: ONE tiny request through the proxy.

        A proxy verified at harvest time can burn minutes later (free lists
        churn hard). The solver calls this right before handing the lease to
        the browser; a dead proxy costs one short request, not a wasted
        20s+ navigation. No scoring writes — only eviction on failure."""
        to = min(max(float(timeout or self.precheck_timeout), 1.5), 12.0)
        ok = False
        try:
            sess = requests.Session()
            sess.trust_env = False
            sess.proxies.update({"http": proxy_url, "https": proxy_url})
            r = sess.get(QUICKCHECK_URL, timeout=to)
            ok = r.status_code in (200, 204)
        except Exception:
            ok = False
        with self._lock:
            self._stats["quick_checks"] = \
                int(self._stats.get("quick_checks", 0)) + 1
            if not ok:
                self._stats["quick_check_dead"] = \
                    int(self._stats.get("quick_check_dead", 0)) + 1
            self._dirty = True
        return ok

    def kill(self, proxy_url: str, reason: str = "precheck"):
        """Evict a proxy that failed the pre-use re-check: it leaves the
        working pool IMMEDIATELY and gets a dead-cache TTL (exponential per
        streak) so the next leases never see it."""
        if not proxy_url:
            return
        now = time.time()
        with self._lock:
            had = any(w.get("proxy") == proxy_url for w in self._working)
            if had:
                self._working = [w for w in self._working
                                 if w.get("proxy") != proxy_url]
                self._stats["alive"] = len(self._working)
                self._stats["purged"] = int(self._stats.get("purged", 0)) + 1
            self._dead[proxy_url] = now + self._dead_ttl(proxy_url)
            self._dirty = True
        self._persist()

    def lease_verified(self, exclude: set = None,
                       max_candidates: int = 4, budget_s: float = None):
        """Lease the next proxy that PASSES the quick re-check.

        Walks up to max_candidates usable leases; each candidate that is
        dead is evicted (kill) and the next one is tried. Returns the lease
        dict of a live proxy, or None when the pool has nothing usable —
        the caller then falls back to a direct solve.

        v4.5.4: optional budget_s caps the TOTAL wall time spent pre-checking
        dead candidates. Real-world testing (2027-01-02) showed free proxies
        churn so fast that a fresh pool can be mostly dead minutes after
        harvest — an unbounded walk then burns up to max_candidates x
        precheck_timeout INSIDE a solve request before the direct fallback
        even starts. A solve caller passes a small budget (e.g. 12s); admin
        refreshes may omit it.
        """
        tried = set()
        t0 = time.time()
        for _ in range(max(1, int(max_candidates))):
            item = self.acquire(exclude=tried)
            if not item:
                break
            px = item.get("proxy")
            if self.quick_check(px):
                return item
            self.kill(px, reason="precheck-dead")
            tried.add(px)
            if budget_s is not None and \
                    (time.time() - t0) >= float(budget_s):
                break
        return None

    def blacklist(self, proxy_url: str):
        if not proxy_url:
            return
        with self._lock:
            self._blacklist.add(proxy_url)
            self._working = [w for w in self._working
                             if w.get("proxy") != proxy_url]
            self._stats["alive"] = len(self._working)
            self._dirty = True
        self._persist()

    def refresh(self, max_probe: int = 64, force: bool = False) -> dict:
        """Manual top-up (GET/POST /proxypool/refresh).

        v3: paced like everything else — the endpoint now respects
        refresh_min_interval (60s) so a monitoring loop cannot trigger
        harvest storms (the exact pattern Railway's abuse detector flags).
        force=True bypasses the manual gate (used by tests).
        Returns the new status; when gated the status carries
        harvest_skipped + retry_in_s instead of probing anything."""
        ok, reason, retry_in = (True, "", 0.0) if force \
            else self._harvest_allowed(manual=True)
        if not ok:
            with self._lock:
                self._stats["harvest_skips"] += 1
                st = self.status()
            st["harvest_skipped"] = True
            st["skip_reason"] = reason
            st["retry_in_s"] = retry_in
            return st
        #  v4.4.0 FIX: do NOT pre-mark _last_refresh here — the mark is
        #  owned by _harvest_mark(manual=True). Pre-marking made the
        #  manual gate inside _harvest() see a fresh timestamp and SKIP
        #  every manual refresh (v4.3.0 regression: probed stayed 0).
        with self._lock:
            self._cand_cache_at = 0.0  # force re-fetch of source lists
        n = self._harvest(max_probe=max_probe, manual=True, force=force)
        st = self.status()
        st["enabled"] = True
        #  honest reporting: -1 means the pacing gate skipped the round
        #  (e.g. the background harvester is mid-round) — never claim
        #  refreshed=True when nothing was probed.
        st["refreshed"] = n >= 0
        if n < 0:
            st["harvest_skipped"] = True
            st["skip_reason"] = "harvest_pacing_or_background_round_running"
        return st

    def status(self) -> dict:
        now = time.time()
        with self._lock:
            ws = sorted(self._working,
                        key=lambda w: -float(w.get("score", 0)))
            in_use = sum(1 for w in ws if w.get("in_use"))
            resting = sum(
                1 for w in ws
                if not w.get("in_use")
                and float(w.get("cooldown_until") or 0) > now)
            return {
                "version": 4,
                "profile": self.profile,
                "alive": len(ws),
                "usable": sum(
                    1 for w in ws
                    if not w.get("in_use")
                    and float(w.get("cooldown_until") or 0) <= now
                    and int(w.get("uses_total") or 0) < self.max_uses_total
                    and not (self._dead.get(w.get("proxy"), 0) > now)),
                "target": self.target_size,
                "in_use": in_use,
                "resting": resting,
                "harvester_running": bool(self._thread
                                          and self._thread.is_alive()),
                "stats": dict(self._stats),
                "harvest_pacing": {
                    "min_interval_s": self.harvest_min_interval,
                    "effective_interval_s": round(
                        self._effective_min_interval(), 1),
                    "max_per_hour": self.max_harvests_per_hour,
                    "last_hour_harvests": len([
                        t for t in self._harvest_times
                        if now - t < 3600.0]),
                    "empty_backoff": self._harvest_backoff,
                    "last_harvest_ago_s": round(
                        now - self._last_harvest, 1) if self._last_harvest else None,
                    "refresh_min_interval_s": self.refresh_min_interval,
                },
                "blacklisted": len(self._blacklist),
                "dead_cached": len(self._dead),
                "anti_burn": {
                    "cooldown_ok_s": self.cooldown_ok,
                    "cooldown_fail_s": self.cooldown_fail,
                    "window_s": self.window_seconds,
                    "max_uses_per_window": self.max_uses_per_window,
                    "max_uses_total": self.max_uses_total,
                    "lease_ttl_s": self.lease_ttl,
                },
                "top": [
                    {
                        "proxy": w.get("proxy"),
                        "cc": w.get("cc"),
                        "asn": (w.get("asn") or "")[:40],
                        "hosting": bool(w.get("hosting")),
                        "latency": w.get("latency"),
                        "score": round(float(w.get("score", 0)), 1),
                        "ok": w.get("successes", 0),
                        "fail": w.get("failures", 0),
                        "uses": w.get("uses_total", 0),
                        "in_use": bool(w.get("in_use")),
                        "rest_s": max(
                            0, round(float(w.get("cooldown_until") or 0)
                                     - now, 1)),
                        "age_min": round((now - float(
                            w.get("verified_at") or 0)) / 60.0, 1),
                    }
                    for w in ws[:10]
                ],
            }

    # convenience for the solver integration -------------------------------
    def solve_proxy(self, exclude: set = None):
        """One-liner for solve paths: proxy URL string or None (go direct)."""
        item = self.acquire(exclude=exclude)
        return item.get("proxy") if item else None


# ------------------------------------------------------------ singleton
_DEFAULT = None
_DEFAULT_LOCK = threading.Lock()


def get_pool(profile: str = None, state_file: str = None) -> FreeProxyPool:
    """Process-wide pool configured from environment variables."""
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            _DEFAULT = FreeProxyPool(
                profile=profile or os.getenv("PROXY_POOL_PROFILE", "solver"),
                target_size=int(os.getenv("PROXY_POOL_TARGET", "8")),
                state_file=state_file or os.getenv("PROXY_POOL_STATE"),
                cooldown_ok=float(os.getenv("PROXY_POOL_COOLDOWN_OK", "60")),
                cooldown_fail=float(
                    os.getenv("PROXY_POOL_COOLDOWN_FAIL", "240")),
                window_seconds=float(
                    os.getenv("PROXY_POOL_WINDOW", "600")),
                max_uses_per_window=int(
                    os.getenv("PROXY_POOL_MAX_USES_WINDOW", "3")),
                max_uses_total=int(
                    os.getenv("PROXY_POOL_MAX_USES_TOTAL", "15")),
                lease_ttl=float(os.getenv("PROXY_POOL_LEASE_TTL", "150")),
                harvest_concurrency=int(
                    os.getenv("PROXY_POOL_HARVEST_CONCURRENCY", "4")),
                harvest_min_interval=float(
                    os.getenv("PROXY_POOL_HARVEST_MIN_INTERVAL", "240")),
                max_harvests_per_hour=int(
                    os.getenv("PROXY_POOL_MAX_HARVESTS_PER_HOUR", "15")),
                refresh_min_interval=float(
                    os.getenv("PROXY_POOL_REFRESH_MIN_INTERVAL", "60")),
                extra_sources=[s for s in
                               (os.getenv("PROXY_POOL_SOURCES") or "").split(",")
                               if s.strip()],
            )
        return _DEFAULT


# ------------------------------------------------------------ CLI
def _cli():
    import argparse
    ap = argparse.ArgumentParser(
        description="ELMINYAWE smart free proxy pool — standalone live test")
    ap.add_argument("--profile", default=os.getenv("PROXY_POOL_PROFILE",
                                                   "solver"),
                    choices=["solver", "strict"])
    ap.add_argument("--probe", type=int, default=48,
                    help="candidate probe budget per harvest")
    ap.add_argument("--timeout", type=float, default=4.0)
    ap.add_argument("--target", type=int, default=8)
    ap.add_argument("--state", default=None)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--watch", type=int, default=0,
                    help="keep harvesting forever, print status every N sec")
    args = ap.parse_args()

    pool = FreeProxyPool(
        profile=args.profile, target_size=args.target,
        state_file=args.state or f"proxy_pool_state_{args.profile}.json",
        probe_timeout=args.timeout, max_probe=max(8, args.probe))

    if args.status:
        print(json.dumps(pool.status(), indent=2, ensure_ascii=False))
        return

    if args.watch:
        pool.ensure()
        try:
            while True:
                time.sleep(args.watch)
                print(json.dumps(pool.status(), ensure_ascii=False),
                      flush=True)
        except KeyboardInterrupt:
            pool.shutdown()
        return

    print(f"[*] ELMINYAWE smart free proxy pool — profile={args.profile}")
    print(f"[*] fetching candidates from {len(pool.sources)} sources ...")
    cands = pool.fetch_candidates()
    print(f"[+] {len(cands)} unique candidates fetched")
    print(f"[*] probing up to {args.probe} candidates "
          f"(timeout {args.timeout}s, two-stage) ...")
    n = pool._harvest(max_probe=args.probe)
    st = pool.status()
    if args.json:
        print(json.dumps(st, indent=2, ensure_ascii=False))
        return
    print(f"[+] harvest done: {n} new alive | pool alive: {st['alive']} "
          f"(target {st['target']})")
    print(f"    probed={st['stats']['probed']} "
          f"harvests={st['stats']['harvests']}")
    print("[*] top proxies:")
    for t in st["top"]:
        kind = "dc" if t["hosting"] else "isp"
        print(f"    {t['proxy']:<28} cc={t['cc']:<3} {kind:<4} "
              f"lat={t['latency']}s score={t['score']:<6} ok={t['ok']} "
              f"uses={t['uses']} age={t['age_min']}m")
    if st["alive"]:
        demo = pool.solve_proxy()
        print(f"[+] acquire() lease demo -> {demo}")
        pool.release(demo, True)
        st2 = pool.status()
        print(f"[+] release(ok) -> cooldown set, alive={st2['alive']}")
    else:
        print("[!] no alive proxies this round — free lists churn; "
              "run again or raise --probe / --timeout")
    print(f"[*] state saved to {pool.state_file}")


if __name__ == "__main__":
    _cli()
