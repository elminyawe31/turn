#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.4.0 unit tests: pre-use quick re-check + eviction + verified lease.

quick_check / kill / lease_verified are exercised against a LOCAL HTTP
sink, so no real proxy or network is needed:
  - a live local sink passes the check and keeps its lease;
  - a dead host fails the check, is killed (leaves working + dead-cached)
    and is never leased again;
  - lease_verified walks past dead candidates to the live one;
  - the worker auto path is exercised at the pool level (lease_verified
    excludes + kills), the full worker loop needs a browser (e2e covers it
    in production).
"""
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from elminyawe import config  # noqa: E402
import elminyawe.proxy_pool as pp  # noqa: E402
from elminyawe.proxy_pool import FreeProxyPool  # noqa: E402


class _Sink(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


class TestQuickCheck(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Sink)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        # hermetic unit: point the quick-check at the local sink over plain
        # http (the local sink is not a CONNECT proxy; the real https/CONNECT
        # path is covered by the pool's two-stage harvest probe in production)
        cls._orig_url = pp.QUICKCHECK_URL
        pp.QUICKCHECK_URL = "http://127.0.0.1:%d/ping" % cls.port

    @classmethod
    def tearDownClass(cls):
        pp.QUICKCHECK_URL = cls._orig_url
        cls.httpd.shutdown()

    def _pool(self):
        td = tempfile.mkdtemp(prefix="qc_")
        p = FreeProxyPool(profile="solver", target_size=2,
                          state_file=os.path.join(td, "s.json"),
                          maintain_interval=3600.0)
        return p

    def _inject(self, p, proxy, score=60.0):
        with p._lock:
            p._working.append({
                "proxy": proxy, "cc": "US", "asn": "test", "exit_ip": "1.2.3.4",
                "hosting": False, "public_proxy": False, "https_ok": True,
                "verified_at": __import__("time").time(), "latency": 0.3,
                "successes": 0, "failures": 0, "fail_streak": 0,
                "uses_total": 0, "win_uses": 0, "win_start": 0.0,
                "last_used": 0.0, "cooldown_until": 0.0,
                "in_use": False, "lease_ts": 0.0, "score": score,
            })
            p._stats["alive"] = len(p._working)

    def test_quick_check_passes_live_proxy(self):
        p = self._pool()
        self.assertTrue(p.quick_check("http://127.0.0.1:%d" % self.port))
        self.assertEqual(p._stats["quick_checks"], 1)
        self.assertEqual(p._stats["quick_check_dead"], 0)
        p.shutdown()

    def test_quick_check_fails_dead_proxy(self):
        p = self._pool()
        self.assertFalse(p.quick_check("http://127.0.0.1:1"))  # nothing listens
        self.assertEqual(p._stats["quick_check_dead"], 1)
        p.shutdown()

    def test_kill_evicts_and_dead_caches(self):
        p = self._pool()
        px = "http://dead.example:9"
        self._inject(p, px)
        p.kill(px)
        with p._lock:
            self.assertEqual([w for w in p._working
                              if w["proxy"] == px], [])
            self.assertGreater(p._dead.get(px, 0), __import__("time").time())
            self.assertEqual(p._stats["purged"], 1)
        # and acquire() must never hand it out again
        self.assertIsNone(p.acquire())
        p.shutdown()

    def test_lease_verified_skips_dead_keeps_live(self):
        p = self._pool()
        live = "http://127.0.0.1:%d" % self.port
        self._inject(p, "http://dead1.example:9")
        self._inject(p, "http://dead2.example:9")
        self._inject(p, live)
        lease = p.lease_verified(max_candidates=5)
        self.assertIsNotNone(lease)
        self.assertEqual(lease["proxy"], live)
        with p._lock:
            remaining = [w["proxy"] for w in p._working]
        # dead1 was tried before live -> evicted; dead2 was never attempted
        # (lease_verified stops at the first live proxy) -> may remain
        self.assertNotIn("http://dead1.example:9", remaining)
        self.assertIn(live, remaining)
        p.release(live, True)
        p.shutdown()

    def test_lease_verified_empty_pool_returns_none(self):
        p = self._pool()
        self._inject(p, "http://dead.example:9")
        self.assertIsNone(p.lease_verified())
        p.shutdown()

    def test_config_v44_knobs(self):
        self.assertIn("PROXY_POOL_AUTO", dir(config))
        self.assertIn("PROXY_POOL_PRECHECK", dir(config))
        self.assertIn("PROXY_POOL_ROTATE_MAX", dir(config))
        self.assertGreaterEqual(config.PROXY_POOL_ROTATE_MAX, 1)
        self.assertGreaterEqual(config.PROXY_POOL_PRECHECK_TIMEOUT, 2)
        self.assertGreaterEqual(config.PROXY_POOL_TARGET, 8)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestManualRefreshGate(unittest.TestCase):
    """v4.4.0 regression: refresh() used to pre-mark _last_refresh before
    calling _harvest(manual=True), so the manual gate inside _harvest
    always skipped the round (probed stayed 0 forever)."""

    def test_manual_refresh_actually_probes(self):
        p = FreeProxyPool(profile="solver", target_size=2,
                          state_file=tempfile.mkdtemp(prefix="rg_") + "/s.json",
                          maintain_interval=3600.0)
        # monkeypatch the probe to avoid the network: every candidate dies
        # (still counts as probed) except our local one-liner below
        calls = {"n": 0}

        def fake_probe(item, timeout=None):
            calls["n"] += 1
            return None

        orig = p._probe
        p._probe = fake_probe
        try:
            st = p.refresh(max_probe=6, force=False)
        finally:
            p._probe = orig
        self.assertGreater(calls["n"], 0,
                           "manual refresh probed nothing (gate bug)")
        self.assertGreaterEqual((st.get("stats") or {}).get("probed", 0), 1)
        # a second immediate refresh IS gated by the 60s manual pace
        st2 = p.refresh(max_probe=6, force=False)
        self.assertTrue(st2.get("harvest_skipped"))
        p.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
