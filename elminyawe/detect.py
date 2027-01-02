# ============================================================
#  ELMINYAWE Smart Inspection (v4.4.1)
#  Fetch the target page and locate the Turnstile widget + its
#  settings (sitekey / action / cdata / widget attributes).
#  Ported from v3.x with fixes, plus the v4.4.1 JS-bundle fallback:
#    - NEW (v4.4.1): SPA pages (React/Vue/Next.js) embed the Turnstile
#      sitekey inside their JavaScript bundles, NOT in the static HTML
#      (real case: railway.com/login — its auth modal key lives in a
#      /assets/*.js chunk). When the HTML yields no sitekey, the
#      inspector now scans the page's <script src> bundles for the
#      0x4AAAA... key shape, bounded (6 bundles, capped bytes), so
#      clients can solve WITHOUT knowing the sitekey.
#    - FIXED: v3.x crashed on import here
#      (info["widget"].group(1)] was a SyntaxError); the widget
#      attribute loop now writes info["widget"][attr] correctly.
#    - NEW: successful inspections are cached per URL for
#      ELMINYAWE_INSPECT_TTL seconds (sitekeys are static page
#      content). Errors are never cached. Tokens are NEVER cached.
# ============================================================
from __future__ import annotations

import re
import ssl
import threading
import time
import urllib.parse
import urllib.request
from typing import Optional

from . import config

RE_DATA_SITEKEY = re.compile(
    r"""data-sitekey\s*=\s*["']([0-9A-Za-z_\-]{20,60})["']""", re.I
)
RE_JSON_SITEKEY = re.compile(r""""sitekey"\s*:\s*"([0-9A-Za-z_\-]{20,60})""", re.I)
RE_TURNSTILE_MARK = re.compile(
    r"""challenges\.cloudflare\.com/turnstile|cf-turnstile-response""", re.I
)
RE_ACTION = re.compile(r"""data-action\s*=\s*["']([^"']{1,120})["']""", re.I)
RE_CDATA = re.compile(r"""data-cdata\s*=\s*["']([^"']{1,300})["']""", re.I)
RE_WIDGET_ATTR = re.compile(
    r"""data-(theme|size|appearance|retry|refresh-expired)\s*=\s*["']([^"']{1,40})["']""",
    re.I,
)
#  v4.4.1: Turnstile production keys are shaped 0x4AAAA + [A-Za-z0-9_-]
#  (e.g. 0x4AAAAAAC1ksDZJd9ksGuf7). The literal "0x4AAAA" prefix makes
#  false positives practically impossible; the trailing-boundary
#  lookahead stops the match at the end of the key token.
RE_JS_SITEKEY = re.compile(
    r"""0x4AAAA[A-Za-z0-9_\-]{12,32}(?![A-Za-z0-9_\-])"""
)
RE_SCRIPT_SRC = re.compile(r"""<script[^>]+src=["']([^"']+)["']""", re.I)
#  SPA pages preload their lazy chunks with <link rel=modulepreload>;
#  the auth-modal bundle that carries the sitekey is usually one of them
RE_LINK_JS = re.compile(
    r"""<link[^>]+href=["']([^"']+\.js[^"']*)["']""", re.I
)
RE_KEY_CONTEXT = re.compile(
    r"""turnstile|sitekey|site_key|captcha""", re.I
)
#  bundles whose FILENAME smells like an auth surface carry the key
#  far more often (railway.com: /assets/modal-CXWnHEKz.js)
RE_AUTHISH_NAME = re.compile(
    r"""modal|auth|login|sign|register|account|captcha|turnstile|form""", re.I
)

MAX_HTML_BYTES = 3_000_000
#  v4.4.1 JS-bundle fallback bounds. Real SPA bundles are BIG — the
#  railway.com auth-modal chunk is 2.15MB with the key at offset 2.14MB,
#  so the per-bundle cap must cover that (learned the hard way: a 1.5MB
#  cap silently truncated the key away). 6MB x 8 bundles worst case is
#  bounded, best-effort and only runs when the HTML had no sitekey.
JS_FALLBACK_MAX_BUNDLES = 8
JS_FALLBACK_MAX_BYTES = 6_000_000
JS_FALLBACK_TIMEOUT = 10

_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 128


def fetch_page(url: str) -> tuple:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": config.REQUEST_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=config.PAGE_FETCH_TIMEOUT, context=ctx) as resp:
        return int(resp.getcode() or 0), resp.read(MAX_HTML_BYTES).decode("utf-8", "replace")


def inspect_html(html: str) -> dict:
    """Pure parse: locate the Turnstile widget in an HTML string."""
    info = {
        "has_turnstile": False,
        "sitekey": None,
        "sitekey_source": None,
        "widget": {},
    }
    if RE_TURNSTILE_MARK.search(html):
        info["has_turnstile"] = True

    match = RE_DATA_SITEKEY.search(html)
    if match:
        info["sitekey"] = match.group(1)
        info["sitekey_source"] = "auto_detected:data-sitekey"
    else:
        match = RE_JSON_SITEKEY.search(html)
        if match:
            info["sitekey"] = match.group(1)
            info["sitekey_source"] = "auto_detected:embedded"

    for key, rx in (("action", RE_ACTION), ("cdata", RE_CDATA)):
        m = rx.search(html)
        if m:
            info["widget"][key] = m.group(1)
    #  v4.0.0 FIX: v3.x had info["widget"].group(1)] here (SyntaxError).
    for m in RE_WIDGET_ATTR.finditer(html):
        attr = m.group(1).lower()
        if attr not in info["widget"]:
            info["widget"][attr] = m.group(2)
    return info


def _rank_sitekey_candidates(text: str) -> Optional[str]:
    """Pick the best 0x4AAAA... key in a JS bundle: a key sitting next to
    a turnstile/sitekey keyword wins; otherwise the most frequent key."""
    hits = list(RE_JS_SITEKEY.finditer(text))
    if not hits:
        return None
    for h in hits:
        window = text[max(0, h.start() - 250): h.end() + 250]
        if RE_KEY_CONTEXT.search(window):
            return h.group(0)
    counts = {}
    for h in hits:
        counts[h.group(0)] = counts.get(h.group(0), 0) + 1
    return max(counts.items(), key=lambda kv: kv[1])[0]


def _scan_bundles_for_sitekey(html: str, base_url: str) -> dict:
    """v4.4.1 fallback: fetch the page's script bundles and look for the
    Turnstile sitekey inside them. Bounded and best-effort: any network
    error on one bundle just skips it."""
    out = {"sitekey": None, "sitekey_source": None,
           "js_bundles_scanned": 0, "js_bundles_total": 0}
    srcs = []
    seen = set()
    for m in RE_SCRIPT_SRC.finditer(html):
        src = (m.group(1) or "").strip()
        if not src or src.startswith("data:") or src.startswith("blob:"):
            continue
        try:
            absu = urllib.parse.urljoin(base_url, src)
        except Exception:
            continue
        if absu not in seen:
            seen.add(absu)
            srcs.append(absu)
    for m in RE_LINK_JS.finditer(html):
        src = (m.group(1) or "").strip()
        if not src or src.startswith("data:") or src.startswith("blob:"):
            continue
        try:
            absu = urllib.parse.urljoin(base_url, src)
        except Exception:
            continue
        if absu not in seen:
            seen.add(absu)
            srcs.append(absu)
    #  same-origin bundles first, then auth-sounding names: the app's
    #  own auth code carries its keys (stable sort keeps document order)
    try:
        origin = urllib.parse.urlsplit(base_url).netloc
    except Exception:
        origin = ""
    srcs.sort(key=lambda s: (
        0 if origin and urllib.parse.urlsplit(s).netloc == origin else 1,
        0 if RE_AUTHISH_NAME.search(s) else 1,
    ))
    out["js_bundles_total"] = len(srcs)

    for src in srcs[:JS_FALLBACK_MAX_BUNDLES]:
        out["js_bundles_scanned"] += 1
        try:
            req = urllib.request.Request(
                src,
                headers={
                    "User-Agent": config.REQUEST_UA,
                    "Accept": "*/*",
                    "Referer": base_url,
                },
            )
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=JS_FALLBACK_TIMEOUT,
                                        context=ctx) as resp:
                body = resp.read(JS_FALLBACK_MAX_BYTES).decode("utf-8", "replace")
        except Exception:
            continue
        key = _rank_sitekey_candidates(body)
        if key:
            out["sitekey"] = key
            out["sitekey_source"] = "auto_detected:js_bundle"
            break
    return out


def inspect_page(url: str) -> dict:
    """Fetch the target page and locate the Turnstile widget + settings
    (cached per URL on success only). SPA pages without a static widget
    fall back to a bounded scan of their JS bundles (v4.4.1)."""
    now = time.time()
    if config.INSPECT_TTL > 0:
        with _CACHE_LOCK:
            hit = _CACHE.get(url)
            if hit and now - hit["ts"] <= config.INSPECT_TTL:
                return dict(hit["info"])

    info = {
        "page_fetched": False,
        "has_turnstile": False,
        "sitekey": None,
        "sitekey_source": None,
        "widget": {},
    }
    try:
        code, html = fetch_page(url)
        info["page_fetched"] = True
        info["http_status"] = code
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info

    parsed = inspect_html(html)
    info.update(parsed)

    #  v4.4.1: SPA fallback — no sitekey in the HTML? scan the bundles.
    if not info.get("sitekey") and html:
        bundle = _scan_bundles_for_sitekey(html, url)
        info["js_bundles_scanned"] = bundle["js_bundles_scanned"]
        info["js_bundles_total"] = bundle["js_bundles_total"]
        if bundle["sitekey"]:
            info["sitekey"] = bundle["sitekey"]
            info["sitekey_source"] = bundle["sitekey_source"]

    if config.INSPECT_TTL > 0:
        with _CACHE_LOCK:
            if len(_CACHE) >= _CACHE_MAX:
                #  drop the oldest entries to keep the cache bounded
                oldest = sorted(_CACHE.items(), key=lambda kv: kv[1]["ts"])[:16]
                for k, _v in oldest:
                    _CACHE.pop(k, None)
            _CACHE[url] = {"ts": now, "info": dict(info)}
    return info
