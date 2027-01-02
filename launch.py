"""ELMINYAWE launcher: one process, one app, explicit listener sockets.

v4.5.2: skips downloading/preloading the native V8 binding unless
ELMINYAWE_V8=true is explicitly enabled.
"""
import asyncio
import os
import socket
import sys
import threading


def _warm_v8():
    """Preload the browserless V8 binding only when V8 is enabled."""
    try:
        from cloudflare_challenge_solver import load as _v8_load
        version = _v8_load()
        print(f"[ELMINYAWE] v8 browserless layer: binding {version} ready",
              flush=True)
    except Exception as exc:
        print(f"[ELMINYAWE] v8 browserless layer unavailable: "
              f"{type(exc).__name__}: {exc}", flush=True)


def resolve_listeners(env=None):
    env = os.environ if env is None else env
    try:
        primary = int(str(env.get("ELMINYAWE_PORT", "8191")).strip() or 8191)
    except (TypeError, ValueError):
        primary = 8191
    if not (1 <= primary <= 65535):
        primary = 8191

    ports = [primary]
    raw = str(env.get("PORT", "") or "").strip()
    if raw.isdigit():
        alias = int(raw)
        if 1 <= alias <= 65535 and alias != primary:
            ports.append(alias)
    return ports


def open_sockets(host, ports):
    socks = []
    for port in ports:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        s.listen(2048)
        s.set_inheritable(True)
        socks.append(s)
    return socks


def main():
    host = os.environ.get("HOST", "0.0.0.0")
    ports = resolve_listeners()
    socks = open_sockets(host, ports)
    os.environ["ELMINYAWE_LISTENERS"] = ",".join(str(p) for p in ports)

    import uvicorn
    from elminyawe import config
    from elminyawe.api import app  # noqa: F401

    if config.V8_ENABLED:
        threading.Thread(target=_warm_v8, daemon=True,
                         name="v8-warmup").start()
    else:
        print("[ELMINYAWE] v8 browserless layer: disabled (safe default)",
              flush=True)

    for port in ports:
        print(f"[ELMINYAWE] API listening on {host}:{port}", flush=True)
    print("[ELMINYAWE] worker: pooled browsers (in-process Chromium, no port)",
          flush=True)

    cfg = uvicorn.Config("elminyawe.api:app", log_level="info", workers=1)
    server = uvicorn.Server(cfg)
    asyncio.run(server.serve(sockets=socks))
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
