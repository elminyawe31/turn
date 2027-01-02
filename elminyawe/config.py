# ============================================================
#  ELMINYAWE Solver - central configuration (v4.5.2)
#  Every value is environment-driven and optional; safe
#  production defaults prevent V8 hangs and missing-Xvfb crashes.
# ============================================================
import os


def _env_int(name: str, default: int, lo=None, hi=None) -> int:
    raw = str(os.environ.get(name, "") or "").strip()
    try:
        value = int(raw) if raw else int(default)
    except (TypeError, ValueError):
        value = int(default)
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value


def _env_bool(name: str, default: bool) -> bool:
    raw = str(os.environ.get(name, "") or "").strip().lower()
    if raw == "":
        return default
    return raw not in ("0", "false", "no", "off")


VERSION = "4.5.4"
SERVICE_NAME = os.environ.get("ELMINYAWE_NAME", "ELMINYAWE Solver")

# --- network / server -----------------------------------------
HOST = os.environ.get("HOST", "0.0.0.0")
PRIMARY_PORT = _env_int("ELMINYAWE_PORT", 8191, 1, 65535)
LOG_LEVEL = os.environ.get("LOG_LEVEL", "info").upper()

# --- solving engine -------------------------------------------
MAX_CONCURRENT = _env_int("MAX_CONCURRENT_SOLVES", 2, 1, 16)
WORKER_WAIT = _env_int("WORKER_WAIT_TIMEOUT", 20, 1, 300)
SOLVE_ATTEMPTS = _env_int("SOLVE_ATTEMPTS", 14, 1, 60)
SOLVE_HARD_LIMIT = _env_int("ELMINYAWE_SOLVE_HARD_LIMIT", 180, 30, 600)

RECYCLE_SOLVES = _env_int("ELMINYAWE_RECYCLE_SOLVES", 40, 1, 10000)
RECYCLE_SECONDS = _env_int("ELMINYAWE_RECYCLE_SECONDS", 900, 30, 86400)

# --- smart inspection ------------------------------------------
PAGE_FETCH_TIMEOUT = _env_int("PAGE_FETCH_TIMEOUT", 15, 1, 120)
INSPECT_TTL = _env_int("ELMINYAWE_INSPECT_TTL", 60, 0, 3600)

# --- async tasks -----------------------------------------------
TASK_TTL = _env_int("TASK_TTL_SECONDS", 1800, 10, 86400)
TASK_WAIT = _env_int("TASK_WAIT_TIMEOUT", 120, 1, 3600)

# --- siteverify -------------------------------------------------
SITEVERIFY_TIMEOUT = _env_int("SITEVERIFY_TIMEOUT", 10, 1, 60)

# --- multi-captcha (v4.0.0) --------------------------------------
AUDIO_MODEL_PATH = os.environ.get(
    "VOSK_MODEL_PATH",
    os.environ.get("ELMINYAWE_AUDIO_MODEL", "")
    or "/app/models/vosk-model-small-en-us-0.15",
)
AUDIO_ENABLED = _env_bool("ELMINYAWE_AUDIO", True)
CAPTCHA_TYPES = ("turnstile", "recaptcha_v2", "recaptcha_v3",
                 "recaptcha_enterprise", "hcaptcha", "auto")

# --- clearance mode (experimental, v4.0.0) ----------------------
CLEARANCE_WAIT_DEFAULT = _env_int("ELMINYAWE_CLEARANCE_WAIT", 45, 5, 180)

# --- smart free-proxy pool (v4.1.0+) -----------------------------
#  v4.5.4 note: default ON (it has been ON in every shipped version).
#  The pool fetches free proxies from 14 auto-updated GitHub lists and
#  probes/filters them with the slow-harvest pacing + anti-burn engine
#  (both designed after the Railway "Network abuse" incident). In the
#  2027-01-02 live test it solved a REAL production Turnstile widget
#  through a harvested free ISP proxy in 3.9s. The auto cascade tries
#  VIP -> pool -> direct; direct stays primary because it is faster.
PROXY_POOL_ENABLED = _env_bool("ELMINYAWE_PROXY_POOL", True)
PROXY_POOL_AUTO = _env_bool("ELMINYAWE_PROXY_POOL_AUTO", True)
PROXY_POOL_PRECHECK = _env_bool("ELMINYAWE_PROXY_POOL_PRECHECK", True)
PROXY_POOL_PRECHECK_TIMEOUT = _env_int("PROXY_POOL_PRECHECK_TIMEOUT", 8, 2, 12)
#  v4.5.4: total wall time the solve path may spend pre-checking dead pool
#  candidates before it hands the job to the direct/VIP cascade. Free lists
#  churn hard (live test: 8/8 quick-checks dead minutes after harvest), and
#  an unbounded walk burned up to 2x8s inside a request. 12s keeps the
#  fallback useful without delaying the reliable direct solve.
POOL_LEASE_BUDGET_S = _env_int("ELMINYAWE_POOL_LEASE_BUDGET_S", 12, 3, 60)
PROXY_POOL_ROTATE_MAX = _env_int("ELMINYAWE_PROXY_POOL_ROTATE_MAX", 4, 1, 8)
PROXY_POOL_PROFILE = (os.environ.get("ELMINYAWE_PROXY_POOL_PROFILE", "solver") or "solver").strip().lower()
PROXY_POOL_TARGET = _env_int("ELMINYAWE_PROXY_POOL_TARGET", 18, 1, 96)
PROXY_POOL_STATE = os.environ.get("ELMINYAWE_PROXY_POOL_STATE", "/tmp/proxy_pool_state.json")
PROXY_POOL_SOURCES = [s.strip() for s in (os.environ.get("ELMINYAWE_PROXY_POOL_SOURCES", "") or "").split(",") if s.strip()]
PROXY_POOL_HARVEST_CONCURRENCY = _env_int("ELMINYAWE_PROXY_POOL_HARVEST_CONCURRENCY", 4, 1, 16)
PROXY_POOL_HARVEST_MIN_INTERVAL = _env_int("ELMINYAWE_PROXY_POOL_HARVEST_MIN_INTERVAL", 240, 30, 3600)
PROXY_POOL_MAX_HARVESTS_PER_HOUR = _env_int("ELMINYAWE_PROXY_POOL_MAX_HARVESTS_PER_HOUR", 15, 1, 60)
PROXY_POOL_REFRESH_MIN_INTERVAL = _env_int("ELMINYAWE_PROXY_POOL_REFRESH_MIN_INTERVAL", 60, 15, 3600)
PROXY_POOL_COOLDOWN_OK = _env_int("PROXY_POOL_COOLDOWN_OK", 60, 5, 3600)
PROXY_POOL_COOLDOWN_FAIL = _env_int("PROXY_POOL_COOLDOWN_FAIL", 240, 30, 7200)
PROXY_POOL_WINDOW = _env_int("PROXY_POOL_WINDOW", 600, 60, 86400)
PROXY_POOL_MAX_USES_WINDOW = _env_int("PROXY_POOL_MAX_USES_WINDOW", 3, 1, 100)
PROXY_POOL_MAX_USES_TOTAL = _env_int("PROXY_POOL_MAX_USES_TOTAL", 15, 1, 1000)
PROXY_POOL_LEASE_TTL = _env_int("PROXY_POOL_LEASE_TTL", 150, 15, 3600)

#  v4.5.0+ VIP exit tier ---------------------------------------------------
PROXY_VIP_LIST = [
    s.strip() for s in (os.environ.get("ELMINYAWE_PROXY_VIP", "") or "").split(",")
    if s.strip()
]

#  v4.5.0+ fast-path (render-injection + precise click schedule) -----------
FASTPATH_ENABLED = _env_bool("ELMINYAWE_FASTPATH", True)
FASTPATH_TIMEOUT = _env_int("ELMINYAWE_FASTPATH_TIMEOUT", 25, 5, 120)

#  v4.5.3/v4.5.4 browserless V8 fast layer ----------------------------------------
#  v4.5.2 disabled this by default after v4.5.0/v4.5.1 freeze reports.
#  v4.5.2's subprocess isolation (spawn + hard kill timeout) makes it safe,
#  and REAL-WORLD testing (2027-01-02) proved the decision:
#    patchright browser (headless AND headed+Xvfb) FAILED to solve a live
#    production Turnstile widget (readwise.io) - the local-fulfill page is
#    not trusted for production sitekeys. The V8 binding solved the SAME
#    widget 4/4 times in 4.5-6.3s directly (no proxy, datacenter IP).
#  Default ON now; set ELMINYAWE_V8=false to opt out.
V8_ENABLED = _env_bool("ELMINYAWE_V8", True)
V8_TIMEOUT = _env_int("ELMINYAWE_V8_TIMEOUT", 20, 3, 120)
V8_PHASE_BUDGET = _env_int("ELMINYAWE_V8_PHASE_BUDGET", 50, 10, 120)
V8_ATTEMPTS = _env_int("ELMINYAWE_V8_ATTEMPTS", 4, 1, 8)
V8_DIRECT_ATTEMPTS = _env_int("ELMINYAWE_V8_DIRECT_ATTEMPTS", 2, 1, 4)
V8_INSTANT_S = _env_int("ELMINYAWE_V8_INSTANT_THRESHOLD", 4, 1, 30)
PROXY_FALLBACK = _env_bool("ELMINYAWE_PROXY_FALLBACK", True)

#  v4.5.0 alternative stealth engine (pydoll) ----------------------------
ENGINE = (os.environ.get("ELMINYAWE_ENGINE", "patchright") or "patchright").strip().lower()
if ENGINE not in ("patchright", "pydoll"):
    ENGINE = "patchright"
PYDOLL_BIN = os.environ.get("ELMINYAWE_PYDOLL_BIN", "") or None
PYDOLL_PROXY = os.environ.get("ELMINYAWE_PYDOLL_PROXY", "") or None

# --- browser posture --------------------------------------------
ALLOWED_BROWSERS = ("chromium", "chrome", "msedge")
BROWSER_DEFAULT = (os.environ.get("ELMINYAWE_BROWSER", "chromium") or "chromium").strip().lower()
if BROWSER_DEFAULT not in ALLOWED_BROWSERS:
    BROWSER_DEFAULT = "chromium"

HEADLESS_DEFAULT = _env_bool("ELMINYAWE_HEADLESS", False)
ELMINYAWE_UA = os.environ.get("ELMINYAWE_UA", "") or None
CHROMIUM_EXTRA_ARGS = os.environ.get("ELMINYAWE_CHROMIUM_ARGS", "") or ""

REQUEST_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

LISTENERS_ENV = "ELMINYAWE_LISTENERS"
