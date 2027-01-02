# Smart-inspection parser tests - pure functions, no network.
import pytest

from elminyawe.detect import inspect_html

PAGE = """
<html><body>
<form action="/submit" method="POST">
  <div class="cf-turnstile"
       data-sitekey="0x4AAAAAAAxxxxxxxxxxxxxx"
       data-action="login"
       data-cdata="cid-12345"
       data-theme="dark"
       data-size="flexible"></div>
  <input name="cf-turnstile-response">
</form>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>
</body></html>
"""


def test_detects_sitekey_from_data_attribute():
    info = inspect_html(PAGE)
    assert info["has_turnstile"] is True
    assert info["sitekey"] == "0x4AAAAAAAxxxxxxxxxxxxxx"
    assert info["sitekey_source"] == "auto_detected:data-sitekey"


def test_detects_action_and_cdata():
    info = inspect_html(PAGE)
    assert info["widget"]["action"] == "login"
    assert info["widget"]["cdata"] == "cid-12345"


def test_detects_widget_attributes():
    info = inspect_html(PAGE)
    assert info["widget"]["theme"] == "dark"
    assert info["widget"]["size"] == "flexible"


def test_json_embedded_sitekey():
    html = '<script>var cfg = {"sitekey": "0x4BBBBBBByyyyyyyyyyyyyy"};</script>'
    info = inspect_html(html)
    assert info["sitekey"] == "0x4BBBBBBByyyyyyyyyyyyyy"
    assert info["sitekey_source"] == "auto_detected:embedded"


def test_no_widget():
    info = inspect_html("<html><body>plain page</body></html>")
    assert info["has_turnstile"] is False
    assert info["sitekey"] is None
    assert info["widget"] == {}


def test_prefers_data_sitekey_over_json():
    info = inspect_html(
        PAGE + '<script>var cfg = {"sitekey": "0x4BBBBBBByyyyyyyyyyyyyy"};</script>'
    )
    assert info["sitekey"] == "0x4AAAAAAAxxxxxxxxxxxxxx"
