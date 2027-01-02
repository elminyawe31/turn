# ============================================================
#  ELMINYAWE reCAPTCHA engine (v4.0.0)
#  Local browser solving, no third-party services:
#
#  v3 / Enterprise (score-based):
#    render a local page with the sitekey, execute the widget with
#    the requested action, read the token. Fully automatic.
#
#  v2 (checkbox):
#    render a local widget page, click the checkbox, read the token.
#    If Google escalates to an interactive challenge, the AUDIO path
#    runs: switch to the audio challenge, download the mp3, decode it
#    (ffmpeg) and transcribe it with the bundled Vosk model, then
#    submit the answer. Honest limits:
#      - Google heavily rate-limits audio for datacenter IPs (it
#        serves image puzzles instead); a residential proxy per
#        request raises the audio path's success rate a lot;
#      - hCaptcha-style image puzzles are NOT solved here.
#  Test keys (official, from each provider's docs) always pass the
#  checkbox without a challenge - ideal for pipeline validation.
# ============================================================
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import wave
from typing import Optional

from . import config
from .engine import CaptchaResult, open_context

RECAPTCHA_API = "https://www.google.com/recaptcha/api.js"
RECAPTCHA_ENT_API = "https://www.google.com/recaptcha/enterprise.js"

ANCHOR_FRAME = 'iframe[src*="api2/anchor"]'
CHALLENGE_FRAME = 'iframe[src*="api2/bframe"]'
TOKEN_TEXTAREA = "#g-recaptcha-response"

AUDIO_BUTTON_SELECTORS = (
    "#audio-button",
    "#recaptcha-audio-button",
    'button[aria-label*="audio" i]',
    'button[title*="audio" i]',
    ".rc-button-audio",
)
DOWNLOAD_SELECTORS = (
    ".rc-audiochallenge-tdownload-link",
    "#audio-download",
    'a[href*="audio.mp3"]',
)
ANSWER_SELECTORS = ("#audio-response", 'input[id*="audio-response" i]')
VERIFY_SELECTORS = ("#recaptcha-verify-button", 'button[id*="verify" i]')


def _v2_page(sitekey: str, enterprise: bool) -> str:
    src = (RECAPTCHA_ENT_API if enterprise else RECAPTCHA_API) + "?hl=en"
    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>ELMINYAWE</title>
    <script src="{src}" async></script>
</head>
<body>
    <div class="g-recaptcha" data-sitekey="{sitekey}"></div>
</body>
</html>
"""


def _v3_page(sitekey: str, action: Optional[str], enterprise: bool) -> str:
    src = (RECAPTCHA_ENT_API if enterprise else RECAPTCHA_API) + f"?render={sitekey}&hl=en"
    ns = "grecaptcha.enterprise" if enterprise else "grecaptcha"
    act = f"'{action}'" if action else "''"
    return f"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>ELMINYAWE</title>
    <script src="{src}"></script>
    <script>
        window.__token = '';
        {ns}.ready(function () {{
            {ns}.execute('{sitekey}', {{action: {act}}}).then(function (token) {{
                window.__token = token;
                var ta = document.getElementById('g-recaptcha-response');
                if (ta) ta.value = token;
            }});
        }});
    </script>
</head>
<body>
    <textarea id="g-recaptcha-response"></textarea>
</body>
</html>
"""


def _click_checkbox(page) -> bool:
    """Click the reCAPTCHA anchor checkbox. Returns True if clicked."""
    try:
        if page.locator(ANCHOR_FRAME).count() == 0:
            return False
    except Exception:
        return False
    for sel in ("#recaptcha-anchor", ".recaptcha-checkbox", "div[role=checkbox]"):
        try:
            loc = page.frame_locator(ANCHOR_FRAME).locator(sel)
            if loc.count() > 0:
                loc.first.click(timeout=2000)
                return True
        except Exception:
            continue
    try:
        page.locator(ANCHOR_FRAME).first.click(timeout=1500)
        return True
    except Exception:
        return False


def _read_token(page) -> Optional[str]:
    try:
        value = page.evaluate(
            """() => {
                const tas = document.querySelectorAll(
                    '#g-recaptcha-response, textarea[name="g-recaptcha-response"]');
                for (const ta of tas) { if (ta.value) return ta.value; }
                return window.__token || '';
            }"""
        )
        if value:
            return value
    except Exception:
        pass
    try:
        value = page.locator(TOKEN_TEXTAREA).first.input_value(timeout=500)
        if value:
            return value
    except Exception:
        pass
    return None


def _challenge_visible(page) -> bool:
    try:
        return page.locator(CHALLENGE_FRAME).count() > 0
    except Exception:
        return False


# ---------------------------------------------------------------
#  Audio challenge path (v2)
# ---------------------------------------------------------------
def _first_attr(page, selectors: tuple, attr: str) -> Optional[str]:
    for sel in selectors:
        try:
            loc = page.frame_locator(CHALLENGE_FRAME).locator(sel)
            if loc.count() > 0:
                return loc.first.get_attribute(attr, timeout=1500)
        except Exception:
            continue
    return None


def _click_in_challenge(page, selectors: tuple) -> bool:
    for sel in selectors:
        try:
            loc = page.frame_locator(CHALLENGE_FRAME).locator(sel)
            if loc.count() > 0:
                loc.first.click(timeout=1500)
                return True
        except Exception:
            continue
    return False


def _mp3_to_wav(mp3_path: str, wav_path: str) -> bool:
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", mp3_path,
             "-ar", "16000", "-ac", "1", wav_path],
            check=True, timeout=60,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return os.path.exists(wav_path)
    except Exception:
        return False


def _vosk_available() -> bool:
    try:
        import vosk  # noqa: F401
    except Exception:
        return False
    return bool(config.AUDIO_MODEL_PATH and os.path.isdir(config.AUDIO_MODEL_PATH))


def _transcribe_wav(wav_path: str) -> Optional[str]:
    """Vosk speech-to-text on a 16kHz mono wav. Returns digits only."""
    if not _vosk_available():
        return None
    try:
        from vosk import Model, KaldiRecognizer
        model = Model(config.AUDIO_MODEL_PATH)
        with wave.open(wav_path, "rb") as wf:
            rec = KaldiRecognizer(model, wf.getframerate())
            rec.SetWords(False)
            text = ""
            while True:
                data = wf.readframes(8000)
                if len(data) == 0:
                    break
                if rec.AcceptWaveform(data):
                    text += rec.Result()
            text += rec.FinalResult()
        import json as _json
        words = []
        for chunk in text.split("{"):
            chunk = "{" + chunk if chunk and not chunk.startswith("{") else chunk
            try:
                words.append(_json.loads(chunk).get("text", ""))
            except Exception:
                continue
        digits = "".join(c for c in " ".join(words) if c.isdigit())
        return digits or None
    except Exception:
        return None


def _solve_audio_challenge(page, context) -> tuple:
    """Download + transcribe + submit the audio challenge.
    Returns (answer_submitted: bool, reason: Optional[str])."""
    if not _vosk_available():
        return False, ("audio model not available on this host "
                       f"(expected at {config.AUDIO_MODEL_PATH})")
    href = _first_attr(page, DOWNLOAD_SELECTORS, "href")
    if not href:
        return False, "audio download link not found in the challenge frame"
    try:
        resp = context.request.get(href, timeout=20000)
        if not resp.ok:
            return False, f"audio download failed (HTTP {resp.status})"
        audio = resp.body()
    except Exception as exc:
        return False, f"audio download failed: {type(exc).__name__}: {exc}"

    with tempfile.TemporaryDirectory() as td:
        mp3_path = os.path.join(td, "challenge.mp3")
        wav_path = os.path.join(td, "challenge.wav")
        with open(mp3_path, "wb") as fh:
            fh.write(audio)
        if not _mp3_to_wav(mp3_path, wav_path):
            return False, "ffmpeg failed to decode the audio challenge"
        answer = _transcribe_wav(wav_path)
    if not answer:
        return False, "speech recognition produced no usable answer"

    submitted = False
    for sel in ANSWER_SELECTORS:
        try:
            loc = page.frame_locator(CHALLENGE_FRAME).locator(sel)
            if loc.count() > 0:
                loc.first.fill(answer, timeout=2000)
                submitted = True
                break
        except Exception:
            continue
    if not submitted:
        return False, "audio answer input not found"
    _click_in_challenge(page, VERIFY_SELECTORS)
    return True, None


# ---------------------------------------------------------------
#  Public flows
# ---------------------------------------------------------------
def run_v2(browser, url: str, sitekey: str, enterprise: bool = False,
           proxy: Optional[str] = None, headless: bool = True,
           useragent: Optional[str] = None,
           attempts: Optional[int] = None,
           deadline: Optional[float] = None) -> CaptchaResult:
    provider = "recaptcha_enterprise" if enterprise else "recaptcha_v2"
    start_time = time.time()
    effective_attempts = max(1, int(attempts or config.SOLVE_ATTEMPTS))
    context = None
    try:
        context, _ua = open_context(browser, headless, useragent, proxy)
        page = context.new_page()

        url_with_slash = url + "/" if not url.endswith("/") else url
        page_data = _v2_page(sitekey, enterprise)
        page.route(url_with_slash, lambda route: route.fulfill(body=page_data, status=200))
        page.goto(url_with_slash, timeout=20000)

        clicked = False
        token = None
        audio_notes = []
        for attempt in range(effective_attempts):
            if deadline and time.time() > deadline:
                token = None
                break
            token = _read_token(page)
            if token:
                break
            if not clicked:
                clicked = _click_checkbox(page)
            time.sleep(0.8)
            if clicked and not token and _challenge_visible(page):
                ok, reason = _solve_audio_challenge(page, context)
                if not ok and reason and reason not in audio_notes:
                    audio_notes.append(reason)
                time.sleep(0.8)

        elapsed = round(time.time() - start_time, 3)
        if token:
            return CaptchaResult(token=token, elapsed_time_seconds=elapsed,
                                 status="success", provider=provider)
        reason = "checkbox produced no token within the attempt budget"
        if audio_notes:
            reason += "; audio challenge: " + "; ".join(audio_notes)
        return CaptchaResult(token=None, elapsed_time_seconds=elapsed,
                             status="failure", reason=reason,
                             provider=provider)
    except Exception as exc:
        return CaptchaResult(token=None,
                             elapsed_time_seconds=round(time.time() - start_time, 3),
                             status="error",
                             reason=f"{type(exc).__name__}: {exc}",
                             provider=provider)
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass


def run_v3(browser, url: str, sitekey: str, action: Optional[str] = None,
           enterprise: bool = False, proxy: Optional[str] = None,
           headless: bool = True, useragent: Optional[str] = None,
           attempts: Optional[int] = None,
           deadline: Optional[float] = None) -> CaptchaResult:
    provider = "recaptcha_enterprise" if enterprise else "recaptcha_v3"
    start_time = time.time()
    effective_attempts = max(2, int(attempts or max(8, config.SOLVE_ATTEMPTS)))
    context = None
    try:
        context, _ua = open_context(browser, headless, useragent, proxy)
        page = context.new_page()

        url_with_slash = url + "/" if not url.endswith("/") else url
        page_data = _v3_page(sitekey, action, enterprise)
        page.route(url_with_slash, lambda route: route.fulfill(body=page_data, status=200))
        page.goto(url_with_slash, wait_until="load", timeout=20000)

        token = None
        for _ in range(effective_attempts):
            if deadline and time.time() > deadline:
                token = None
                break
            token = _read_token(page)
            if token:
                break
            time.sleep(0.8)

        elapsed = round(time.time() - start_time, 3)
        if token:
            return CaptchaResult(token=token, elapsed_time_seconds=elapsed,
                                 status="success", provider=provider)
        return CaptchaResult(
            token=None, elapsed_time_seconds=elapsed, status="failure",
            reason="grecaptcha.execute produced no token; check that the "
                   "sitekey is a v3/enterprise score key and is registered "
                   "for the target domain",
            provider=provider)
    except Exception as exc:
        return CaptchaResult(token=None,
                             elapsed_time_seconds=round(time.time() - start_time, 3),
                             status="error",
                             reason=f"{type(exc).__name__}: {exc}",
                             provider=provider)
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
