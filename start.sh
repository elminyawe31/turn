#!/usr/bin/env bash
# ============================================================
#  ELMINYAWE Solver - container entrypoint (v4.5.2)
#  Self-healing virtual display (Xvfb :99) + safe fallback to
#  headless mode when Xvfb cannot start in a bare container.
# ============================================================
set -e
cd "$(dirname "$0")"
export PYTHONPATH="$(pwd)"
export PYTHONUNBUFFERED=1

PYBIN="$(command -v python || command -v python3 || true)"
if [ -z "$PYBIN" ]; then
  echo "[ELMINYAWE] FATAL: no python interpreter found on PATH" >&2
  exit 1
fi

HOST="${HOST:-0.0.0.0}"
ELMINYAWE_PORT="${ELMINYAWE_PORT:-8191}"
export ELMINYAWE_PORT

VER="$("$PYBIN" -c 'from elminyawe import config; print(config.VERSION)' 2>/dev/null || echo unknown)"
echo "[ELMINYAWE] Solver v${VER} - starting"

#  headed stealth mode (default): guarantee a live XServer on :99
if [ "${ELMINYAWE_HEADLESS:-false}" = "false" ] && [ -z "${DISPLAY:-}" ]; then
  if command -v Xvfb >/dev/null 2>&1; then
    rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 2>/dev/null || true
    mkdir -p /tmp/.X11-unix 2>/dev/null || true
    Xvfb :99 -screen 0 1280x720x24 -ac -nolisten tcp >/dev/null 2>&1 &
    XVFB_PID=$!
    for _ in $(seq 1 20); do
      [ -S /tmp/.X11-unix/X99 ] && break
      sleep 0.25
    done
    if kill -0 "$XVFB_PID" 2>/dev/null && [ -S /tmp/.X11-unix/X99 ]; then
      export DISPLAY=:99
      echo "[ELMINYAWE] virtual display ready on :99 (pid=${XVFB_PID}, headed stealth mode)"
    else
      echo "[ELMINYAWE] WARNING: Xvfb failed to bind :99, switching to ELMINYAWE_HEADLESS=true"
      export ELMINYAWE_HEADLESS=true
    fi
  else
    echo "[ELMINYAWE] WARNING: Xvfb not found, switching to ELMINYAWE_HEADLESS=true"
    export ELMINYAWE_HEADLESS=true
  fi
fi

"$PYBIN" - <<'PY'
import glob, os
try:
    import patchright  # noqa: F401
    print("[ELMINYAWE] engine driver: ready")
except Exception as exc:
    print(f"[ELMINYAWE] WARNING: engine driver import failed: {exc}")
cache = os.path.expanduser("~/.cache/ms-playwright")
hits = sorted(glob.glob(os.path.join(cache, "chromium-*")))
chrome = bool(glob.glob(os.path.join(cache, "chrome-*"))) or os.path.exists("/opt/google/chrome/chrome")
if hits:
    detail = os.path.basename(hits[-1]) + (" + chrome channel" if chrome else "")
    print(f"[ELMINYAWE] browser: ready -> {detail}")
else:
    print("[ELMINYAWE] WARNING: chromium not found in patchright cache")
PY

if [ "${ELMINYAWE_AUDIO:-true}" != "false" ]; then
  MODEL_DIR="${VOSK_MODEL_PATH:-/app/models/vosk-model-small-en-us-0.15}"
  if [ ! -d "$MODEL_DIR" ]; then
    MODEL_PARENT="$(dirname "$MODEL_DIR")"
    if ! mkdir -p "$MODEL_PARENT" 2>/dev/null; then
      MODEL_PARENT="/tmp/elminyawe-models"
      MODEL_DIR="$MODEL_PARENT/vosk-model-small-en-us-0.15"
      mkdir -p "$MODEL_PARENT" 2>/dev/null || true
      export VOSK_MODEL_PATH="$MODEL_DIR"
    fi
    (
      "$PYBIN" - <<'PY_AUDIO' || true
import os, time, urllib.request, zipfile
model = os.environ.get("VOSK_MODEL_PATH") or "/app/models/vosk-model-small-en-us-0.15"
if not os.path.isdir(model):
    try:
        import vosk  # noqa: F401
    except Exception:
        os.system("pip install --no-cache-dir vosk >/dev/null 2>&1")
    for attempt in range(2):
        try:
            parent = os.path.dirname(model) or "/tmp"
            os.makedirs(parent, exist_ok=True)
            tmp = "/tmp/.vosk_model.zip"
            urllib.request.urlretrieve(
                "https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip", tmp)
            zipfile.ZipFile(tmp).extractall(parent)
            os.remove(tmp)
            print("[ELMINYAWE] audio model ready (lazy bootstrap)", flush=True)
            break
        except Exception as exc:
            print(f"[ELMINYAWE] audio model bootstrap failed (attempt {attempt+1}): {exc}", flush=True)
            time.sleep(2)
PY_AUDIO
    ) &
  fi
fi

exec "$PYBIN" launch.py
