# ============================================================
#  ELMINYAWE connectivity diagnostics + browser info (v4.0.0)
#  Some Turnstile widgets route parts of their challenge through
#  IPv6-only Cloudflare endpoints (e.g. brunhild.challenges.
#  cloudflare.com has AAAA records and NO A records at all). On
#  IPv4-only hosts those challenges can never complete. We probe
#  both paths once and reuse the result to (a) explain failed
#  solves with targeted hints and (b) power GET /diagnose.
#  Ported unchanged from v3.x.
# ============================================================
from __future__ import annotations

import glob
import os
import socket
import time

from .util import now_ms

IPV6_PROBE_HOST = "brunhild.challenges.cloudflare.com"
IPV4_PROBE_HOST = "challenges.cloudflare.com"
_PROBE_CACHE = {"ts": 0.0, "v4": None, "v6": None}
_PROBE_TTL = 300.0


def tcp_probe(host, family=None, timeout=3.0):
    """TCP connect to host:443. Returns (ok, detail, elapsed_ms)."""
    t0 = now_ms()
    try:
        infos = socket.getaddrinfo(host, 443, family, socket.SOCK_STREAM)
    except Exception as exc:
        return False, f"dns: {type(exc).__name__}", now_ms() - t0
    last_err = None
    for _fam, _typ, _proto, _cn, sa in infos[:4]:
        sock = None
        try:
            sock = socket.socket(_fam, _typ, _proto)
            sock.settimeout(timeout)
            sock.connect(sa)
            return True, f"connected to {sa[0]}", now_ms() - t0
        except Exception as exc:
            last_err = exc
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
    return False, f"connect failed: {last_err}", now_ms() - t0


def connectivity_probe() -> dict:
    """Cached (TTL) probe of the IPv4 and IPv6 paths to the challenge infra."""
    now = time.time()
    if _PROBE_CACHE["v4"] is None or now - _PROBE_CACHE["ts"] > _PROBE_TTL:
        _PROBE_CACHE["v4"] = tcp_probe(IPV4_PROBE_HOST, socket.AF_INET)
        _PROBE_CACHE["v6"] = tcp_probe(IPV6_PROBE_HOST, socket.AF_INET6)
        _PROBE_CACHE["ts"] = now
    return _PROBE_CACHE


def failure_hints(provider: str = "turnstile") -> list:
    """Targeted hints appended to failed solves (smart inspection)."""
    hints = []
    probe = connectivity_probe()
    v4_ok, v4_detail, _ = probe["v4"]
    v6_ok, v6_detail, _ = probe["v6"]
    if not v4_ok:
        hints.append(
            "This host has no outbound IPv4 path at all "
            "(" + str(v4_detail) + "); captcha solving is impossible "
            "from here. Check outbound firewall/egress rules."
        )
        return hints
    if provider == "turnstile" and not v6_ok:
        hints.append(
            "This host has no usable IPv6 egress (" + str(v6_detail) + "). "
            "Some Turnstile widgets route parts of their challenge through "
            "IPv6-only Cloudflare endpoints (e.g. " + IPV6_PROBE_HOST +
            " has no IPv4 address at all), so those challenges cannot "
            "complete here. Fixes: pass an IPv6-capable 'proxy' per "
            "request, or enable Outbound IPv6 (Railway: Settings > "
            "Networking > Enable Outbound IPv6, then redeploy), or deploy "
            "on an IPv6-enabled host. Widgets that stay on dual-stack "
            "endpoints keep working normally."
        )
        return hints
    if not hints:
        if provider in ("recaptcha_v2", "recaptcha_enterprise"):
            hints.append(
                "Connectivity looks healthy, so Google's risk engine "
                "escalated past the checkbox. For the audio path use a "
                "residential 'proxy' (datacenter IPs often get image "
                "puzzles instead of audio), raise maxTimeout, and retry."
            )
        elif provider == "hcaptcha":
            hints.append(
                "Connectivity looks healthy, so hCaptcha's risk engine did "
                "not auto-pass. This engine does not solve image puzzles: "
                "use a cleaner residential 'proxy' to raise auto-pass odds."
            )
        else:
            hints.append(
                "Connectivity to the challenge infrastructure looks healthy, "
                "so the failure is widget-side (the interactive challenge "
                "rejected the browser fingerprint/IP risk): retry, raise "
                "maxTimeout, or pass a cleaner 'proxy'."
            )
    return hints


def browser_info() -> tuple:
    """(ok, detail) - is a patchright-managed browser present?"""
    cache = os.path.expanduser("~/.cache/ms-playwright")
    hits = sorted(glob.glob(os.path.join(cache, "chromium-*")))
    if not hits:
        return False, "chromium browser not found (patchright install missing)"
    detail = os.path.basename(hits[-1])
    #  chrome channel (real Google Chrome, like the reference Docker recipe)
    if (glob.glob(os.path.join(cache, "chrome-*"))
            or os.path.exists("/opt/google/chrome/chrome")):
        detail += " + chrome channel"
    return True, detail
