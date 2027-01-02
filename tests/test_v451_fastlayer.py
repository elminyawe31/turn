#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.5.1 fast-layer ladder unit tests (no network, no browser).

The native V8 call is monkeypatched; what is under test is the ladder
logic production proved fragile on 2026-12-27:

  - instant (< V8_INSTANT_S) failure  == "cannot connect" (dead proxy)
  - waited failure                    == "challenge failed" (proxy alive)
  - dead explicit proxy  -> switch to the auto cascade (PROXY_FALLBACK)
  - alive explicit proxy -> v3.x semantics kept (no fallback)
  - direct attempts are retried (challenge randomness) and capped
  - every binding error is captured with its real message (no bare SolverError)
"""
import os
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from elminyawe import config, pool

URL = "https://example.com/signup"
KEY = "1x00000000000000000000AA"


def _params(proxy=None):
    return {"kind": "solve", "url": URL, "sitekey": KEY, "proxy": proxy}


def make_fake(seqs):
    """Fake native binding: consumes (sleep_s, token|None, err) per call."""
    calls = []

    def fake(proxy, params, wait):
        if seqs:
            sleep_s, token, err = seqs.pop(0)
        else:
            sleep_s, token, err = 0.0, None, "no_token: fake exhausted"
        calls.append({"proxy": proxy, "wait": wait})
        if sleep_s:
            time.sleep(sleep_s)
        return token, err

    fake.calls = calls
    return fake


@pytest.fixture(autouse=True)
def _fast_clock(monkeypatch):
    # tiny instant threshold: a fake call returning in <0.05s reads as
    # "instant" (dead proxy); sleeping 0.08s reads as "waited" (alive)
    monkeypatch.setattr(config, "V8_ENABLED", True)   # v4.5.2 flipped the default to False
    monkeypatch.setattr(config, "V8_INSTANT_S", 0.05)
    monkeypatch.setattr(config, "V8_ATTEMPTS", 4)
    monkeypatch.setattr(config, "V8_DIRECT_ATTEMPTS", 2)
    monkeypatch.setattr(config, "V8_PHASE_BUDGET", 50)
    monkeypatch.setattr(config, "V8_TIMEOUT", 20)
    monkeypatch.setattr(config, "PROXY_FALLBACK", True)
    # v4.5.4: isolate the ladder from the machine's real proxy pool state.
    # These tests assert exact attempt ladders (e.g. explicit -> direct);
    # a live pool state file (/tmp/proxy_pool_state.json) would lease REAL
    # proxies in _auto_head() and change the expected sequence.
    monkeypatch.setattr(config, "PROXY_POOL_ENABLED", False)
    monkeypatch.setattr(config, "PROXY_POOL_AUTO", False)
    monkeypatch.setattr(config, "PROXY_VIP_LIST", [])
    monkeypatch.setattr(pool, "_V8_OK", True)
    yield


# ------------------------------------------------------------- normalization
def test_normalize_bare_host_gets_scheme():
    assert pool._normalize_v8_proxy("1.2.3.4:8080") == "http://1.2.3.4:8080"


def test_normalize_keeps_schemes_and_empties():
    assert pool._normalize_v8_proxy("socks5://1.2.3.4:1080") == \
        "socks5://1.2.3.4:1080"
    assert pool._normalize_v8_proxy("http://u:p@1.2.3.4:8080") == \
        "http://u:p@1.2.3.4:8080"
    assert pool._normalize_v8_proxy(None) is None
    assert pool._normalize_v8_proxy("   ") is None


# ------------------------------------------------------- explicit proxy path
def test_explicit_dead_proxy_switches_to_auto(monkeypatch):
    fake = make_fake([
        (0.0, None, "SolverError: solve_failed: ... (ProxyConnect)"),
        (0.0, "T" * 40, None),            # direct rescue
    ])
    monkeypatch.setattr(pool, "_v8_call", fake)
    res, switched = pool._v8_fast_layer(
        _params("http://127.0.0.1:9"), time.time() + 120,
        auto=False, explicit=True)
    assert switched is True
    assert res is not None and res.status == "success"
    assert res.turnstile_value == "T" * 40
    assert [c["proxy"] for c in fake.calls] == ["http://127.0.0.1:9", None]


def test_explicit_dead_proxy_without_fallback_stays_explicit(monkeypatch):
    monkeypatch.setattr(config, "PROXY_FALLBACK", False)
    fake = make_fake([(0.0, None, "SolverError: ... (ProxyConnect)")])
    monkeypatch.setattr(pool, "_v8_call", fake)
    res, switched = pool._v8_fast_layer(
        _params("http://127.0.0.1:9"), time.time() + 120,
        auto=False, explicit=True)
    assert res is None and switched is False
    assert len(fake.calls) == 1     # v3.x semantics: browser honors explicit


def test_explicit_alive_but_failed_keeps_v3_semantics(monkeypatch):
    fake = make_fake([(0.08, None, "SolverError: no_token ...")])
    monkeypatch.setattr(pool, "_v8_call", fake)
    res, switched = pool._v8_fast_layer(
        _params("http://10.0.0.1:3128"), time.time() + 120,
        auto=False, explicit=True)
    assert res is None and switched is False
    assert len(fake.calls) == 1     # alive proxy: no cascade, browser retries it


# ------------------------------------------------------------ auto path
def test_auto_direct_retry_lifts_flakiness(monkeypatch):
    fake = make_fake([
        (0.08, None, "SolverError: no_token ..."),   # direct attempt 1
        (0.0, "U" * 40, None),                       # direct attempt 2
    ])
    monkeypatch.setattr(pool, "_v8_call", fake)
    res, switched = pool._v8_fast_layer(
        _params(None), time.time() + 120, auto=True, explicit=False)
    assert switched is False
    assert res is not None and res.status == "success"
    assert len(fake.calls) == 2
    assert all(c["proxy"] is None for c in fake.calls)


def test_attempt_cap_respected(monkeypatch):
    monkeypatch.setattr(config, "V8_ATTEMPTS", 2)
    fake = make_fake([(0.08, None, "no_token")] * 10)
    monkeypatch.setattr(pool, "_v8_call", fake)
    res, _ = pool._v8_fast_layer(
        _params(None), time.time() + 120, auto=True, explicit=False)
    assert res is None
    assert len(fake.calls) <= 2


def test_direct_instant_failure_stops_retrying(monkeypatch):
    fake = make_fake([
        (0.0, None, "SolverError: dns failure"),   # direct instant fail
    ])
    monkeypatch.setattr(pool, "_v8_call", fake)
    res, _ = pool._v8_fast_layer(
        _params(None), time.time() + 120, auto=True, explicit=False)
    assert res is None
    assert len(fake.calls) == 1     # connect-level: a retry cannot help


# ------------------------------------------------------------ _v8_call itself
def test_v8_call_reads_dict_outcome(monkeypatch):
    mod = types.ModuleType("cloudflare_challenge_solver")
    mod.turnstile = lambda **kw: {"token": "V" * 40, "verdict": "passed"}
    monkeypatch.setitem(sys.modules, "cloudflare_challenge_solver", mod)
    monkeypatch.setattr(pool, "_V8_INPROC", True)   # spawned child cannot see fake modules
    monkeypatch.setattr(pool, "_V8_OK", None)
    token, err = pool._v8_call(None, {"url": URL, "sitekey": KEY}, 10)
    assert token == "V" * 40 and err is None


def test_v8_call_captures_binding_error(monkeypatch):
    pytest.importorskip(
        "cloudflare_challenge_solver",
        reason="native binding not installed (pip install cloudflare-challenge-solver)")
    from cloudflare_challenge_solver import SolverError
    mod = types.ModuleType("cloudflare_challenge_solver")

    def boom(**kw):
        # exactly what the real binding raises on a dead proxy
        raise SolverError(
            "solve_failed",
            "document request failed: client error (ProxyConnect)")

    mod.turnstile = boom
    monkeypatch.setitem(sys.modules, "cloudflare_challenge_solver", mod)
    monkeypatch.setattr(pool, "_V8_INPROC", True)   # spawned child cannot see fake modules
    monkeypatch.setattr(pool, "_V8_OK", None)
    token, err = pool._v8_call("http://x:1", {"url": URL, "sitekey": KEY}, 10)
    assert token is None
    assert "ProxyConnect" in err and "SolverError" in err


# ------------------------------------------------------------ stats ring
def test_v8_stats_ring_records_attempts(monkeypatch):
    fake = make_fake([(0.0, "W" * 40, None)])
    monkeypatch.setattr(pool, "_v8_call", fake)
    pool._v8_fast_layer(_params(None), time.time() + 120,
                        auto=True, explicit=False)
    st = pool.v8_status()
    assert st["ok"] >= 1
    assert st["recent"] and st["recent"][-1]["outcome"] == "token"
    assert st["recent"][-1]["via"] == "direct"


def test_pool_auto_off_skips_pool_lease(monkeypatch):
    """ELMINYAWE_PROXY_POOL_AUTO=false: the fast layer must NOT lease pool
    proxies (v4.5.0 semantics) - direct only."""
    monkeypatch.setattr(config, "PROXY_POOL_ENABLED", True)
    monkeypatch.setattr(config, "PROXY_POOL_AUTO", False)
    lease_calls = []
    monkeypatch.setattr(pool, "_lease_verified_proxy",
                        lambda max_candidates=4: lease_calls.append(1) or None)
    fake = make_fake([(0.0, "Z" * 40, None)])
    monkeypatch.setattr(pool, "_v8_call", fake)
    res, switched = pool._v8_fast_layer(
        _params(None), time.time() + 120, auto=False, explicit=False)
    assert res is not None and res.turnstile_value == "Z" * 40
    assert lease_calls == []          # no lease when AUTO is off
    assert switched is False
