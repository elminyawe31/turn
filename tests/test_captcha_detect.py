# Multi-provider detection tests - pure functions, no network.
from elminyawe.captcha_detect import detect_captcha, OFFICIAL_TEST_SITEKEYS

TURNSTILE_PAGE = """
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>
<div class="cf-turnstile" data-sitekey="0x4AAAAAAAxxxxxxxxxxxxxx" data-action="login"></div>
<input name="cf-turnstile-response">
"""

RECAPTCHA_V2_PAGE = """
<script src="https://www.google.com/recaptcha/api.js"></script>
<div class="g-recaptcha" data-sitekey="6LeIxAcTAAAAAJcZVRqyHh71UMIEGNQ_MXjiZKhI"></div>
"""

RECAPTCHA_V3_PAGE = """
<script src="https://www.google.com/recaptcha/api.js?render=6LeIxAcTAAAAAJcZVRqyHh71UMIEGNQ_MXjiZKhI"></script>
<script>grecaptcha.execute('6LeIxAcTAAAAAJcZVRqyHh71UMIEGNQ_MXjiZKhI', {action: 'home'}).then()</script>
"""

RECAPTCHA_ENT_PAGE = """
<script src="https://www.google.com/recaptcha/enterprise.js?render=6Lexxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"></script>
"""

HCAPTCHA_PAGE = """
<script src="https://js.hcaptcha.com/1/api.js"></script>
<div class="h-captcha" data-sitekey="10000000-ffff-ffff-ffff-000000000001"></div>
"""


def test_turnstile_detected():
    info = detect_captcha(TURNSTILE_PAGE)
    assert info["provider"] == "turnstile"
    assert info["sitekey"] == "0x4AAAAAAAxxxxxxxxxxxxxx"
    assert info["action"] == "login"


def test_recaptcha_v2_detected():
    info = detect_captcha(RECAPTCHA_V2_PAGE)
    assert info["provider"] == "recaptcha"
    assert info["recaptcha_kind"] == "v2"
    assert info["sitekey"] == OFFICIAL_TEST_SITEKEYS["recaptcha"]


def test_recaptcha_v3_detected_with_render_param():
    info = detect_captcha(RECAPTCHA_V3_PAGE)
    assert info["provider"] == "recaptcha"
    assert info["recaptcha_kind"] == "v3"
    assert info["sitekey"] == OFFICIAL_TEST_SITEKEYS["recaptcha"]
    assert info["action"] == "home"


def test_recaptcha_enterprise_detected():
    info = detect_captcha(RECAPTCHA_ENT_PAGE)
    assert info["provider"] == "recaptcha"
    assert info["recaptcha_kind"] == "enterprise"
    assert info["sitekey"] == "6Lexxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


def test_hcaptcha_detected():
    info = detect_captcha(HCAPTCHA_PAGE)
    assert info["provider"] == "hcaptcha"
    assert info["sitekey"] == OFFICIAL_TEST_SITEKEYS["hcaptcha"]


def test_no_captcha():
    info = detect_captcha("<html><body>nothing here</body></html>")
    assert info["provider"] == "none"


def test_turnstile_wins_over_recaptcha_marker():
    #  a page embedding both: turnstile is the primary provider
    info = detect_captcha(TURNSTILE_PAGE + RECAPTCHA_V2_PAGE)
    assert info["provider"] == "turnstile"
