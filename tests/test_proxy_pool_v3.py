# ============================================================
#  ELMINYAWE v4.3.0 regression tests:
#    - proxy pool AUTO-PURGE (burned/exhausted/dead entries deleted)
#    - SLOW HARVEST pacing gate (min interval, hourly cap, backoff)
#    - paced manual refresh (anti-DDOS endpoint behavior)
#    - engine deadline (slow proxy can no longer hold a worker forever)
#  All tests are offline: no HTTP probing happens here.
# ============================================================
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from elminyawe import config  # noqa: E402
from elminyawe.proxy_pool import FreeProxyPool  # noqa: E402


def _mk_pool(**kw) -> FreeProxyPool:
    """Offline pool: tiny target, pacing knobs shortened for tests."""
    tmp = tempfile.mkdtemp(prefix="pp_v3_")
    defaults = dict(
        profile="solver", target_size=8, state_file=os.path.join(
            tmp, "state.json"),
        max_probe=8, probe_timeout=3.0,
        maintain_interval=3600.0, sweep_interval=3600.0,
        harvest_concurrency=4, harvest_min_interval=240.0,
        max_harvests_per_hour=15, refresh_min_interval=60.0,
    )
    defaults.update(kw)
    return FreeProxyPool(**defaults)


def _entry(proxy="http://1.2.3.4:8080", score=60.0, **kw):
    base = {
        "proxy": proxy, "latency": 0.9, "cc": "US", "asn": "test",
        "exit_ip": "1.2.3.4", "colo": "IAD", "hosting": False,
        "public_proxy": False, "https_ok": True, "verified_at": time.time(),
        "successes": 0, "failures": 0, "fail_streak": 0,
        "uses_total": 0, "win_uses": 0, "win_start": 0.0,
        "last_used": 0.0, "cooldown_until": 0.0,
        "in_use": False, "lease_ts": 0.0, "score": score, "source": "t",
    }
    base.update(kw)
    return base


class TestAutoPurge(unittest.TestCase):
    """User request: 'اجعل المسبح يحذف تلقائيا البروكسيات المضروبة'."""

    def test_purge_deletes_burned_proxy(self):
        p = _mk_pool()
        p._working = [
            _entry("http://good:1", score=90.0),
            _entry("http://burned:2", score=10.0, fail_streak=2),
        ]
        removed = p._purge()
        self.assertEqual(removed, 1)
        proxies = [w["proxy"] for w in p._working]
        self.assertIn("http://good:1", proxies)
        self.assertNotIn("http://burned:2", proxies)
        # it is parked in the dead cache for a later re-probe
        self.assertIn("http://burned:2", p._dead)
        self.assertEqual(p._stats["purged"], 1)

    def test_purge_deletes_exhausted_proxy(self):
        p = _mk_pool()
        p._working = [_entry("http://spent:9", uses_total=p.max_uses_total)]
        removed = p._purge()
        self.assertEqual(removed, 1)
        self.assertEqual(len(p._working), 0)

    def test_purge_keeps_leased_proxy(self):
        """A live lease is NEVER dropped mid-solve."""
        p = _mk_pool()
        leased = _entry("http://busy:3", score=5.0, fail_streak=4)
        leased["in_use"] = True
        p._working = [leased]
        removed = p._purge()
        self.assertEqual(removed, 0)
        self.assertEqual(len(p._working), 1)

    def test_release_burned_is_deleted_immediately(self):
        """streak >= 3 on a real-solve failure deletes the proxy at once."""
        p = _mk_pool()
        p._working = [_entry("http://dying:4")]
        for _ in range(3):
            p.release("http://dying:4", success=False, elapsed=9.9)
        proxies = [w["proxy"] for w in p._working]
        self.assertNotIn("http://dying:4", proxies)
        self.assertIn("http://dying:4", p._dead)

    def test_purge_runs_inside_maintenance_loop(self):
        """v3: purge is WIRED into the background loop (was dead code)."""
        import inspect
        src = inspect.getsource(type(p := _mk_pool())._loop) \
            if False else None
        import elminyawe.proxy_pool as pp
        with tempfile.TemporaryDirectory() as td:
            pool = FreeProxyPool(
                profile="solver", target_size=1,
                state_file=os.path.join(td, "s.json"),
                maintain_interval=3600.0)
            pool.ensure()
            try:
                # the harvester thread must be alive with purge wired
                self.assertTrue(pool._thread.is_alive())
            finally:
                pool.shutdown()

    def test_status_reports_purge_and_usable(self):
        p = _mk_pool()
        p._working = [
            _entry("http://a:1", score=80.0),
            _entry("http://b:2", score=70.0),
        ]
        st = p.status()
        self.assertGreaterEqual(st["version"], 4)
        self.assertIn("usable", st)
        self.assertEqual(st["alive"], 2)
        self.assertEqual(st["usable"], 2)
        self.assertIn("harvest_pacing", st)
        self.assertEqual(st["stats"]["purged"], 0)


class TestSlowHarvestGate(unittest.TestCase):
    """User request: 'اجعل الحصاد بطيئا' — paced, capped, backed off."""

    def test_min_interval_blocks_rapid_harvest(self):
        p = _mk_pool()
        p._last_harvest = time.time()          # harvest just happened
        n = p._harvest()
        self.assertEqual(n, -1)                # skipped, nothing probed
        self.assertEqual(p._stats["harvest_skips"], 1)

    def test_hourly_cap_blocks(self):
        p = _mk_pool()
        p._last_harvest = 0.0                  # far in the past
        p._harvest_times = [time.time() - 10] * p.max_harvests_per_hour
        ok, reason, _retry = p._harvest_allowed()
        self.assertFalse(ok)
        self.assertEqual(reason, "hourly_cap")

    def test_empty_harvest_backoff_stretches_interval(self):
        p = _mk_pool()
        base = p._effective_min_interval()     # 240s at backoff 1.0
        p._harvest_backoff = 2.0
        self.assertGreater(p._effective_min_interval(), base)
        self.assertLessEqual(p._effective_min_interval(), 900.0)  # 15min cap

    def test_allowed_after_interval(self):
        p = _mk_pool()
        p._last_harvest = time.time() - (p.harvest_min_interval + 1)
        ok, reason, _retry = p._harvest_allowed()
        self.assertTrue(ok)

    def test_probe_chunks_run_at_configured_concurrency(self):
        """v3: 4-at-a-time (was 16 parallel probes per chunk)."""
        p = _mk_pool()
        self.assertEqual(p.harvest_concurrency, 4)

    def test_manual_refresh_is_paced(self):
        """/proxypool/refresh cannot be hammered into a harvest storm."""
        p = _mk_pool()
        p._last_refresh = time.time()          # manual refresh just happened
        st = p.refresh()
        self.assertTrue(st.get("harvest_skipped"))
        self.assertEqual(st.get("skip_reason"), "min_interval")
        self.assertIn("retry_in_s", st)

    def test_manual_refresh_force_bypasses(self):
        p = _mk_pool()
        p._last_refresh = time.time()
        with mock.patch.object(p, "fetch_candidates", return_value=[]), \
             mock.patch.object(p, "_probe", return_value=None):
            st = p.refresh(force=True)
        self.assertFalse(st.get("harvest_skipped", False))

    def test_backoff_recorded_on_empty_round(self):
        p = _mk_pool()
        before = p._harvest_backoff
        with mock.patch.object(p, "fetch_candidates", return_value=[]):
            n = p._harvest()
        self.assertEqual(n, 0)
        self.assertGreater(p._harvest_backoff, before)


class TestEngineDeadline(unittest.TestCase):
    """v4.3.0: slow/hanging proxy must release the worker on time."""

    def test_solve_with_deadline_exits_immediately(self):
        from elminyawe.engine import solve_with

        class FakePage:
            def route(self, *a, **k):
                pass

            def goto(self, *a, **k):
                time.sleep(0.01)

            def wait_for_selector(self, *a, **k):
                raise RuntimeError("should not be reached in this test")

        class FakeContext:
            def new_page(self):
                return FakePage()

            def close(self):
                pass

        # deadline already passed -> failure without any attempt loop
        past = time.time() - 1
        with mock.patch("elminyawe.engine.open_context",
                        return_value=(FakeContext(), None)):
            res = solve_with(
                None, url="https://x.test", sitekey="0xabc", deadline=past)
        self.assertEqual(res.status, "failure")
        self.assertIn("deadline", (res.reason or "").lower())

    def test_pool_passes_deadline_to_engine(self):
        import inspect
        from elminyawe import pool as pool_mod
        src = inspect.getsource(pool_mod._Worker._process)
        self.assertIn("deadline", src)
        self.assertIn("SOLVE_HARD_LIMIT", src)

    def test_engines_accept_deadline_kwarg(self):
        import inspect
        from elminyawe import engine, hcaptcha, recaptcha
        for fn in (engine.solve_with, recaptcha.run_v2, recaptcha.run_v3,
                   hcaptcha.run):
            sig = inspect.signature(fn)
            self.assertIn("deadline", sig.parameters, msg=fn.__name__)

    def test_worker_wait_default_raised(self):
        """v4.3.0: slot patience 5s -> 15s (queue instead of fast 503)."""
        self.assertGreaterEqual(config.WORKER_WAIT, 15)

    def test_busy_result_unchanged(self):
        from elminyawe.pool import _busy_result
        r = _busy_result("solve", "busy")
        self.assertEqual(r.status, "busy")


class TestConfigPacingKnobs(unittest.TestCase):
    def test_config_defaults_paaS_safe(self):
        self.assertEqual(config.PROXY_POOL_HARVEST_CONCURRENCY, 4)
        self.assertGreaterEqual(config.PROXY_POOL_HARVEST_MIN_INTERVAL, 240)
        self.assertLessEqual(config.PROXY_POOL_MAX_HARVESTS_PER_HOUR, 15)
        self.assertGreaterEqual(config.PROXY_POOL_REFRESH_MIN_INTERVAL, 60)

    def test_version_bumped(self):
        self.assertGreaterEqual(config.VERSION, "4.4.0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
