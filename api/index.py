"""Vercel serverless entrypoint for the Dzeck FastAPI backend.

- Redirects writable state to /tmp (Vercel FS is read-only).
- Makes the repo-root backend/ package importable regardless of how
  Vercel bundles includeFiles (function-dir or project-root relative).
- Exposes the FastAPI `app` for the @vercel/python ASGI handler.
"""

import os
import sys

# ── /tmp writable defaults (never override explicit env) ─────────────
os.environ.setdefault("MCP_CONFIG_PATH", "/tmp/mcp.json")
# User homes live ON THE INSTABOX MACHINE's persistent 20 GB /data disk.
# This value is only used to BUILD the absolute path strings the backend
# passes to the sandbox API (files are created on the machine, never on
# the read-only Vercel FS). The old default (/tmp/users) wrote every user
# file into the machine's 2 GB RAM-backed tmpfs — volatile AND tiny.
os.environ.setdefault("USER_HOME_ROOT", "/data/users")

# Vercel FS is read-only except /tmp: create runtime dirs defensively so
# a misconfigured env value can never crash the whole function import.
for _dir in ("/tmp/mcp", "/tmp/users", "/tmp/uploads", "/tmp/logs"):
    try:
        os.makedirs(_dir, exist_ok=True)
    except OSError:
        pass

# The lambda's HOME (/home/sbx_*) is read-only, and vendored browser_use's
# module-level BrowserProfile() mkdirs ~/Downloads at import time. Point
# HOME (and XDG dirs) at writable /tmp BEFORE importing the app.
os.environ["HOME"] = "/tmp"
os.environ.setdefault("XDG_CACHE_HOME", "/tmp/.cache")
os.environ.setdefault("XDG_CONFIG_HOME", "/tmp/.config")
os.environ.setdefault("XDG_DATA_HOME", "/tmp/.local/share")

# ── backend import path ───────────────────────────────────────────────
_API_DIR = os.path.dirname(os.path.abspath(__file__))


def _resolve_redis_host_to_ip() -> None:
    """Pre-resolve REDIS_HOST to an IPv4 literal.

    On Vercel lambdas glibc getaddrinfo intermittently fails with
    "[Errno 16] Device or resource busy" inside thread executors, which
    breaks every redis-py connect. MongoDB Atlas is unaffected because
    mongodb+srv resolves through dnspython. Resolving once at import and
    connecting by IP sidesteps the broken path entirely (Redis client is
    plaintext + AUTH, so no TLS/SNI hostname dependency). Result cached
    in /tmp so warm instances skip DNS entirely.
    """
    import re
    import socket
    import time

    host = os.environ.get("REDIS_HOST") or ""
    if not host or re.match(r"^\d{1,3}(\.\d{1,3}){3}$", host):
        return

    cache = "/tmp/.dns_" + re.sub(r"[^A-Za-z0-9]", "_", host)
    try:
        with open(cache) as fh:
            ip = fh.read().strip()
        if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip):
            os.environ["REDIS_HOST"] = ip
            return
    except Exception:
        pass

    ip = None
    last_err = None
    for _ in range(3):
        try:
            infos = socket.getaddrinfo(host, None, family=socket.AF_INET)
            ip = infos[0][4][0]
            break
        except Exception as exc:
            last_err = f"getaddrinfo: {type(exc).__name__}: {exc}"
            time.sleep(0.4)
    if not ip:
        try:  # dnspython fallback (proven to work in this environment)
            import dns.resolver

            answers = dns.resolver.resolve(host, "A")
            ip = str(answers[0])
        except Exception as exc:
            last_err = f"{last_err} | dnspython: {type(exc).__name__}: {exc}"
    if not ip:
        print(f"[entrypoint] REDIS host resolve FAILED: {last_err}", flush=True)
        return
    os.environ["REDIS_HOST"] = ip
    print(f"[entrypoint] REDIS host {host} -> {ip}", flush=True)
    try:
        with open(cache, "w") as fh:
            fh.write(ip)
    except Exception:
        pass


_resolve_redis_host_to_ip()

_CANDIDATES = [
    os.path.join(os.getcwd(), "backend"),
    os.path.join(_API_DIR, "backend"),
    os.path.normpath(os.path.join(_API_DIR, "..", "backend")),
    os.path.normpath(os.path.join(_API_DIR, "..", "..", "backend")),
]
for _cand in _CANDIDATES:
    if os.path.isdir(os.path.join(_cand, "app")) and _cand not in sys.path:
        sys.path.insert(0, _cand)
        break

# ── vendored browser_use (CDP-only, no playwright) ────────────────────
# browser-use 0.8.1 + minimal pure-CDP deps are vendored under
# backend/_vendor so the agent can drive the remote sandbox Chrome via
# CDP without pulling playwright / browser-use's full dependency tree
# (which blows past the 250 MB Vercel function size limit).
_VENDOR_CANDIDATES = [
    os.path.join(os.getcwd(), "backend", "_vendor"),
    os.path.join(_API_DIR, "backend", "_vendor"),
    os.path.normpath(os.path.join(_API_DIR, "..", "backend", "_vendor")),
    os.path.normpath(os.path.join(_API_DIR, "..", "..", "backend", "_vendor")),
]
for _vdir in _VENDOR_CANDIDATES:
    if os.path.isdir(os.path.join(_vdir, "browser_use")) and _vdir not in sys.path:
        sys.path.insert(0, _vdir)
        break

from app.main import app  # noqa: E402

handler = app
