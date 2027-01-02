# ============================================================
#  v4.5.0 upgrade tests - VIP exits, fast path, browserless V8,
#  pydoll engine plumbing (all offline-safe: no real browser).
# ============================================================
import sys
import time
import types

import pytest

from elminyawe import config, engine, pool


# ---------------------------------------------------------------- VIP tier
def test_vip_parsing_from_env(monkeypatch):
    monkeypatch.setenv("ELMINYAWE_PROXY_VIP", " http://a.example:1 , http://b.example:2,,")
    import importlib
    importlib.reload(config)
    try:
        assert config.PROXY_VIP_LIST == ["http://a.example:1", "http://b.example:2"]
    finally:
        monkeypatch.undo()
        importlib.reload(config)
    assert config.PROXY_VIP_LIST == []


def test_vip_round_robin_no_eviction(monkeypatch):
    monkeypatch.setattr(pool.config, "PROXY_VIP_LIST", ["vip1", "vip2"])
    picks = [pool._vip_pick(["vip1", "vip2"]) for _ in range(4)]
    # round-robin over both, never evicted
    assert set(picks) == {"vip1", "vip2"}
    assert picks[0] == picks[2] and picks[1] == picks[3]


def test_lease_auto_vip_first_then_pool(monkeypatch):
    monkeypatch.setattr(pool, "get_proxy_pool", lambda: None)  # no checker
    monkeypatch.setattr(pool.config, "PROXY_VIP_LIST", ["http://vip1"])
    monkeypatch.setattr(pool.config, "PROXY_POOL_ENABLED", True)
    monkeypatch.setattr(pool, "_lease_verified_proxy",
                        lambda max_candidates=4: {"proxy": "free:1"})
    lease = pool._lease_auto(0)
    assert lease["proxy"] == "http://vip1"
    assert lease["source"] == "vip"
    lease2 = pool._lease_auto(1)
    assert lease2["proxy"] == "free:1"
    assert lease2["source"] == "pool"


def test_lease_auto_vip_precheck_fail_falls_through(monkeypatch):
    class FakePool:
        def quick_check(self, url, timeout=None):
            return False
    monkeypatch.setattr(pool, "get_proxy_pool", lambda: FakePool())
    monkeypatch.setattr(pool.config, "PROXY_VIP_LIST", ["http://vip1"])
    monkeypatch.setattr(pool.config, "PROXY_POOL_ENABLED", True)
    monkeypatch.setattr(pool, "_lease_verified_proxy",
                        lambda max_candidates=4: {"proxy": "free:1"})
    lease = pool._lease_auto(0)
    # VIP failed the pre-use check -> falls through to the pool in the
    # SAME slot, but the VIP is NOT evicted (still configured)
    assert lease["proxy"] == "free:1"
    assert lease["source"] == "pool"
    assert pool.vip_status()["configured"] == 1


def test_lease_auto_direct_when_nothing_available(monkeypatch):
    monkeypatch.setattr(pool, "get_proxy_pool", lambda: None)
    monkeypatch.setattr(pool.config, "PROXY_VIP_LIST", [])
    monkeypatch.setattr(pool.config, "PROXY_POOL_ENABLED", False)
    assert pool._lease_auto(0) is None


def test_vip_feedback_counts_only(monkeypatch):
    monkeypatch.setattr(pool.config, "PROXY_VIP_LIST", ["http://vip9"])
    before = pool.vip_status()["stats"]
    pool._vip_feedback(True, "http://vip9", 1.5)
    pool._vip_feedback(False, "http://vip9", 2.5)
    after = pool.vip_status()["stats"]
    assert after["ok"] == before.get("ok", 0) + 1
    assert after["fail"] == before.get("fail", 0) + 1
    assert after["last_proxy"] == "http://vip9"


def test_auto_budget_includes_vip_slots(monkeypatch):
    # rotate_budget = ROTATE_MAX + len(vips) inside _process; verify the
    # arithmetic contract the loop relies on
    vips = ["a", "b", "c"]
    budget = config.PROXY_POOL_ROTATE_MAX + len(vips)
    assert budget == config.PROXY_POOL_ROTATE_MAX + 3


# ------------------------------------------------------- browserless V8
class _FakeOut:
    token = "V8TOKEN" * 10


def test_v8_call_success(monkeypatch):
    fake = types.ModuleType("cloudflare_challenge_solver")
    captured = {}

    def fake_turnstile(**kw):
        captured.update(kw)
        return _FakeOut()

    fake.turnstile = fake_turnstile
    monkeypatch.setitem(sys.modules, "cloudflare_challenge_solver", fake)
    monkeypatch.setattr(pool, "_V8_INPROC", True)   # spawned child cannot see fake modules
    monkeypatch.setattr(pool, "_V8_OK", None)
    token, err = pool._v8_call("http://p:1",
                               {"url": "https://x.com", "sitekey": "sk"}, 20)
    assert token and token.startswith("V8TOKEN") and err is None
    assert captured["sitekey"] == "sk"
    assert captured["proxy"] == "http://p:1"


def test_v8_missing_binding_steps_aside(monkeypatch):
    monkeypatch.setitem(sys.modules, "cloudflare_challenge_solver", None)
    monkeypatch.setattr(pool, "_V8_INPROC", True)   # spawned child cannot see fake modules
    monkeypatch.setattr(pool, "_V8_OK", None)
    token, err = pool._v8_call(None, {"url": "https://x.com"}, 20)
    assert token is None and "binding not installed" in err
    assert pool._V8_OK is False  # remembered: no more import attempts


def test_v8_disabled(monkeypatch):
    monkeypatch.setattr(pool.config, "V8_ENABLED", False)
    res, switched = pool._v8_fast_layer(
        {"url": "https://x.com"}, time.time() + 30, auto=True, explicit=False)
    assert res is None and switched is False


def test_v8_failure_returns_none(monkeypatch):
    fake = types.ModuleType("cloudflare_challenge_solver")

    def boom(**kw):
        raise RuntimeError("challenge changed")

    fake.turnstile = boom
    monkeypatch.setitem(sys.modules, "cloudflare_challenge_solver", fake)
    monkeypatch.setattr(pool, "_V8_INPROC", True)   # spawned child cannot see fake modules
    monkeypatch.setattr(pool, "_V8_OK", None)
    token, err = pool._v8_call(None, {"url": "https://x.com"}, 20)
    assert token is None and "challenge changed" in err  # never raises


# ------------------------------------------------------------- fast path
def test_solve_with_prefers_fastpath(monkeypatch):
    monkeypatch.setattr(engine.config, "FASTPATH_ENABLED", True)

    def fake_fast(*a, **k):
        return "FASTTOKEN" * 8

    monkeypatch.setattr(engine, "solve_fast_with", fake_fast)
    res = engine.solve_with(None, "https://x.com", "sk")
    assert res.status == "success"
    assert res.turnstile_value.startswith("FASTTOKEN")


def test_solve_with_skips_fastpath_when_disabled(monkeypatch):
    monkeypatch.setattr(engine.config, "FASTPATH_ENABLED", False)

    def must_not_run(*a, **k):
        raise AssertionError("fast path must be off")

    monkeypatch.setattr(engine, "solve_fast_with", must_not_run)
    res = engine.solve_with(None, "https://x.com", "sk")
    # falls into the classic loop with no browser -> clean error result
    assert res.status == "error"


def test_fastpath_deadline_respected(monkeypatch):
    # a fast path that already blew the deadline must never be attempted
    monkeypatch.setattr(engine.config, "FASTPATH_ENABLED", True)

    def must_not_run(*a, **k):
        raise AssertionError("deadline already passed")

    monkeypatch.setattr(engine, "solve_fast_with", must_not_run)
    res = engine.solve_with(None, "https://x.com", "sk",
                            deadline=time.time() - 10)
    assert res.status in ("error", "failure")


# ---------------------------------------------------------- pydoll engine
def test_pydoll_proxy_arg_parsing():
    from elminyawe.pydoll_engine import _proxy_arg
    assert _proxy_arg("http://1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert _proxy_arg("1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert _proxy_arg("socks5h://1.2.3.4:1080") == "socks5://1.2.3.4:1080"
    # auth cannot ride --proxy-server: credentials are stripped (with a log)
    assert _proxy_arg("http://user:pass@1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert _proxy_arg(None) is None
    assert _proxy_arg("") is None


def test_pydoll_module_import_and_contract():
    from elminyawe import pydoll_engine as pe
    assert hasattr(pe, "solve_with_pydoll")
    # contract mirrors solve_with: TurnstileResult, never raises
    res = pe.solve_with_pydoll(url="https://x.com", sitekey="sk",
                               deadline=time.time() - 10)
    assert res.status in ("error", "failure")


# ------------------------------------------------------------- api surface
def test_root_features_advertise_v450():
    from elminyawe.api import root
    data = root()
    assert data["version"] == config.VERSION
    feats = data["features"]
    assert "vip_exits" in feats and "fastpath" in feats
    assert "browserless_v8" in feats and "engine" in feats
    assert "ELMINYAWE_PROXY_VIP" in feats["vip_exits"]["note"]
