# ============================================================
#  ELMINYAWE Solver - production image (v4.5.3)
#  Ubuntu 24.04 + Xvfb + Chromium + the solver API.
#  v4.5.3: V8 browserless layer enabled by default (real-world
#  tested 4/4 on a live production Turnstile widget). The free
#  proxy pool ships OFF - its harvesting pattern got a Railway
#  workspace suspended once before (see old README v4.4 notes).
# ============================================================
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    HOST=0.0.0.0 \
    ELMINYAWE_PORT=8191 \
    ELMINYAWE_V8=true \
    ELMINYAWE_PROXY_POOL=false \
    TZ=UTC

RUN set -eux; \
    echo 'Acquire::ForceIPv4 "true";' > /etc/apt/apt.conf.d/99force-ipv4; \
    echo 'Acquire::Retries "5";' > /etc/apt/apt.conf.d/80retries; \
    apt-get -o APT::Update::Error-Mode=any update -y; \
    apt-get install -y --no-install-recommends \
      python3 python3-pip python3-venv \
      xvfb chromium chromium-driver \
      fonts-liberation fonts-dejavu-core fonts-noto-color-emoji \
      libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 \
      libdrm2 libdbus-1-3 libxkbcommon0 libatspi2.0-0 libxcomposite1 \
      libxdamage1 libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 \
      libcairo2 libasound2t64 \
      ca-certificates curl wget procps bash tini; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# dependencies first (cached layer)
COPY requirements.txt ./
RUN python3 -m pip install --break-system-packages --no-cache-dir \
      -r requirements.txt

# the rest of the service
COPY . /app

# patchright-managed Chromium (system chromium stays as fallback channel)
RUN python3 -m patchright install chromium || \
    echo "[ELMINYAWE] patchright download failed - system apt chromium will be used"

# vosk model dir (start.sh lazy-bootstraps the small en-us model)
RUN mkdir -p /app/models

EXPOSE 8191

STOPSIGNAL SIGTERM

# start.sh: Xvfb :99 + engine checks + launch.py (uvicorn, explicit sockets)
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash", "/app/start.sh"]
