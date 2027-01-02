# End-to-end engine tests - NEED a real (patchright) Chromium + network.
# Skipped automatically when no browser is installed.
# Every provider is exercised with its OFFICIAL TEST sitekey (documented
# by the provider for integration testing; always passes without a
# human puzzle) - the token proves the full local pipeline works.
import glob
import os

import pytest

from elminyawe.engine import TurnstileSolver
from elminyawe.recaptcha import run_v2, run_v3
from elminyawe.hcaptcha import run as run_hcaptcha

_CACHE = os.path.expanduser("~/.cache/ms-playwright")
pytestmark = pytest.mark.skipif(
    not glob.glob(os.path.join(_CACHE, "chromium-*")),
    reason="patchright chromium not installed on this host",
)

CF_TEST = "https://challenges.cloudflare.com/"
RECAPTCHA_TEST_KEY = "6LeIxAcTAAAAAJcZVRqyHh71UMIEGNQ_MXjiZKhI"
HCAPTCHA_TEST_KEY = "10000000-ffff-ffff-ffff-000000000001"
CF_DUMMY = "XXXX.DUMMY.TOKEN.XXXX"


def test_turnstile_dummy_token():
    solver = TurnstileSolver(headless=True, attempts=8)
    res = solver.solve(url=CF_TEST, sitekey="1x00000000000000000000AA")
    assert res.status == "success", res.reason
    assert res.turnstile_value == CF_DUMMY


def test_recaptcha_v3_test_key():
    pw_browser = None  # run_v3 needs a browser object
    from patchright.sync_api import sync_playwright
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        res = run_v3(browser, url=CF_TEST, sitekey=RECAPTCHA_TEST_KEY,
                     headless=True, attempts=10)
        assert res.status == "success", res.reason
        assert res.token and len(res.token) >= 40
    finally:
        pw.stop()


def test_recaptcha_v2_test_key():
    from patchright.sync_api import sync_playwright
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        res = run_v2(browser, url=CF_TEST, sitekey=RECAPTCHA_TEST_KEY,
                     headless=True, attempts=8)
        assert res.status == "success", res.reason
        assert res.token and len(res.token) >= 40
    finally:
        pw.stop()


def test_hcaptcha_test_key():
    from patchright.sync_api import sync_playwright
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        res = run_hcaptcha(browser, url=CF_TEST, sitekey=HCAPTCHA_TEST_KEY,
                           headless=True, attempts=8)
        assert res.status == "success", res.reason
        assert res.token and len(res.token) >= 20
    finally:
        pw.stop()
