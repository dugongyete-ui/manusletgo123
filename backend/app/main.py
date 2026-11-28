from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from contextlib import asynccontextmanager
from typing import Optional
import logging
import asyncio
import os

from app.core.config import get_settings
from app.infrastructure.storage.mongodb import get_mongodb
from app.infrastructure.storage.redis import get_redis
from app.interfaces.dependencies import get_agent_service
from app.interfaces.api.routes import router
from app.infrastructure.logging import setup_logging
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.infrastructure.models.documents import AgentDocument, SessionDocument, UserDocument, ProjectDocument, FileFavoriteDocument, KnowledgeDocument, ScheduledTaskDocument, AgentProfileDocument
from app.infrastructure.build_guard import ensure_fresh_frontend
from beanie import init_beanie

# Initialize logging system
setup_logging()
logger = logging.getLogger(__name__)

# Load configuration
settings = get_settings()

# Startup readiness flag — True once MongoDB + Redis are fully initialized
_app_ready = False


async def _init_databases() -> None:
    """Initialize MongoDB/Beanie and Redis in the background so uvicorn
    starts accepting requests (and healthchecks) immediately.

    Self-healing: MongoDB/Beanie retries FOREVER with a growing backoff
    (3 s → 30 s cap) instead of giving up after 5 attempts. Giving up left
    the serverless instance permanently stuck in the "starting" gate — even
    after Atlas recovered, a warm broken instance never became ready (new
    requests kept hitting the same unhealthy instance). With the endless
    loop, the instance always converges to ready as soon as the network
    cooperates; the machine keep-alive ping keeps the instance warm while
    it waits.
    """
    global _app_ready

    attempt = 0
    delay = 3.0
    while True:
        attempt += 1
        try:
            logger.info(f"DB init attempt {attempt} — connecting to MongoDB…")
            await get_mongodb().initialize()
            await init_beanie(
                database=get_mongodb().client[settings.mongodb_database],
                document_models=[AgentDocument, SessionDocument, UserDocument, ProjectDocument, FileFavoriteDocument, KnowledgeDocument, ScheduledTaskDocument, AgentProfileDocument],
            )
            logger.info("Successfully initialized Beanie")
            break
        except Exception as exc:
            logger.error(f"MongoDB/Beanie initialization failed (attempt {attempt}): {exc}")
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 30.0)

    try:
        await get_redis().initialize()
        logger.info("Successfully initialized Redis")
    except Exception as exc:
        logger.error(f"Redis initialization failed: {exc} — continuing without Redis")

    _app_ready = True
    logger.info("Application fully ready — all services initialized")

    # ── Recurring agent runs (scheduleTask) ──────────────────────────────
    # The scheduler only starts once the database is ready; it feeds due
    # prompts into their sessions through the normal chat pathway.
    try:
        from app.interfaces.dependencies import get_scheduler_service
        get_scheduler_service().start()
    except Exception as exc:
        logger.error(f"Scheduler service failed to start: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Application startup - Dzeck AI Agent initializing")

    # ── Agent runtime contract: environment validation (v1.0) ──────────
    # environment.template.json declares required variables; presence-only
    # check (values NEVER logged). Missing required vars log a WARNING —
    # the server still boots so the operator can fix the env and restart.
    try:
        from app.domain.services.manus_registry.runtime_config import (
            get_runtime_config,
            validate_environment,
        )
        validate_environment()
        cfg = get_runtime_config()
        logger.info(
            "Runtime contract loaded: max_steps=%s task_timeout_ms=%s "
            "context_max_messages=%s shell_timeout_ms=%s (source=%s)",
            cfg.agent.max_steps, cfg.agent.task_timeout_ms,
            cfg.agent.context_max_messages,
            cfg.transports.shell_timeout_ms, cfg.source,
        )
    except Exception:  # noqa: BLE001 — contract loading must never kill boot
        logger.warning("Runtime contract validation failed", exc_info=True)

    # Self-heal the compiled frontend: a reprovision/snapshot restore can roll
    # frontend/dist back to an old build while the source stays new (observed
    # in production — the chat UI suddenly lost the collapsible-prompt/copy
    # fixes). Rebuild in a background thread; fail-open, never blocks startup.
    ensure_fresh_frontend()

    # ── MCP activation (best-effort, fail-open) ──────────────────────────
    # Materialise a per-environment mcp.json (instabox / E2B runtime / z.ai)
    # when the configured file is missing so MCP servers are genuinely
    # ACTIVE from startup. An existing user config is always respected.
    try:
        from app.domain.services.mcp.environment import (
            detect_environment,
            ensure_mcp_config,
        )

        if ensure_mcp_config() is None:
            logger.info(
                "MCP: using existing config at %s (environment=%s)",
                get_settings().mcp_config_path,
                detect_environment(),
            )
    except Exception:  # noqa: BLE001 — MCP must never kill boot
        logger.warning("MCP bootstrap skipped (non-fatal)", exc_info=True)

    # ── DB init: MOVED OUT of the lifespan loop ─────────────────────────
    # Vercel's Python runtime abandons the lifespan event loop after startup
    # completes — a background task spawned here STARVES forever (its pymongo
    # monitors die with "connection is already closed") while requests run on
    # a DIFFERENT, persistent loop. Database init therefore happens lazily on
    # the REQUEST loop (see database_readiness_guard → _kick_and_wait_init),
    # which is proven to reach MongoDB fine (verified via /diag-net?deep=1).
    # The server still accepts /health immediately, so platform healthchecks
    # pass while the first real API request carries the init.

    try:
        yield
    finally:
        logger.info("Application shutdown - Dzeck AI Agent terminating")
        # Stop the recurring-run scheduler before tearing down services.
        try:
            from app.interfaces.dependencies import get_scheduler_service
            await get_scheduler_service().stop()
        except Exception:
            pass
        await get_mongodb().shutdown()
        await get_redis().shutdown()

        logger.info("Cleaning up AgentService instance")
        try:
            await asyncio.wait_for(get_agent_service().shutdown(), timeout=30.0)
            logger.info("AgentService shutdown completed successfully")
        except asyncio.TimeoutError:
            logger.warning("AgentService shutdown timed out after 30 seconds")
        except Exception as exc:
            logger.error(f"Error during AgentService cleanup: {str(exc)}")


app = FastAPI(title="Dzeck AI Agent", lifespan=lifespan)

# Lazy single-flight DB init — runs on the REQUEST event loop (the lifespan
# loop is abandoned by the serverless runtime and any task spawned there
# starves; verified: pymongo ping succeeds on the request loop, dies on the
# lifespan loop). The first API request carries the init; later requests
# either benefit from it (ready) or add more inline progress.
_init_task: Optional[asyncio.Task] = None


async def _kick_and_wait_init(max_wait: float = 20.0) -> None:
    global _init_task
    if _app_ready:
        return
    if _init_task is None or _init_task.done():
        _init_task = asyncio.create_task(_init_databases())
    try:
        # shield: a timeout here must NOT cancel the init task — it keeps
        # running on the (persistent) request loop for the next request.
        await asyncio.wait_for(asyncio.shield(_init_task), timeout=max_wait)
    except asyncio.TimeoutError:
        pass
    except Exception:  # noqa: BLE001 — init failures are retried by design
        pass


# Database-backed routes must not run before Beanie has initialized the
# document models.  Beanie installs the class-level query fields (for example
# UserDocument.email) during init_beanie, so allowing an API request through
# during the background startup task causes an AttributeError rather than a
# useful service-unavailable response.
@app.middleware("http")
async def database_readiness_guard(request, call_next):
    path = request.url.path.rstrip("/") or "/"
    is_api_health = path == "/api/v1/health"
    if path.startswith("/api/") and not is_api_health and not _app_ready:
        # First real API request carries the DB init on this loop (bounded
        # inline wait; healthy Atlas completes in a few seconds, comfortably
        # inside the frontend's 30 s axios timeout).
        await _kick_and_wait_init()
        if not _app_ready:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "starting",
                    "ready": False,
                    "detail": "The API is still initializing. Please retry shortly.",
                },
                headers={"Retry-After": "3"},
            )
    return await call_next(request)

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register exception handlers
register_exception_handlers(app)

# Register routes
app.include_router(router, prefix="/api/v1")


# Health check — returns 200 immediately; reports readiness in body
@app.get("/health")
async def health_check():
    """Lightweight health endpoint — always 200 so deployment healthchecks pass.

    Also doubles as a MACHINE KEEP-ALIVE: every frontend page-load pings
    /health (HomePage onMounted). The instabox machine auto-suspends after
    30 idle minutes (free plan, unconfigurable) and a suspended machine is
    the single biggest source of the "first AI response takes forever"
    complaint. Each /health hit therefore fires a cheap, fire-and-forget
    ping to the sandbox API tunnel so machine activity tracks real user
    presence — while the user is actively using the app the machine never
    idles out; when they leave, it can sleep normally.
    """
    # Fire-and-forget machine ping — never block or fail the health response.
    try:
        import httpx
        from app.core.config import get_settings

        sandbox_health = (
            (get_settings().sandbox_base_url or "").rstrip("/")
            + "/health"
        )
        if sandbox_health.startswith("http"):
            async def _ping_machine() -> None:
                try:
                    async with httpx.AsyncClient(timeout=8) as client:
                        await client.get(sandbox_health)
                except Exception:
                    pass

            asyncio.ensure_future(_ping_machine())
    except Exception:
        pass

    return {"status": "ok", "ready": _app_ready}


@app.get("/diag-net")
async def diag_net(deep: int = 0):
    """TEMPORARY egress diagnostics — DNS / TCP / TLS reachability from inside
    the serverless function. Lives OUTSIDE the /api/* starting-gate so it can
    answer while the app is still initializing. Reveals no secrets (hostnames
    and pass/fail only). Remove once Atlas connectivity is stable.

    ?deep=1 additionally creates a real AsyncMongoClient from MONGODB_URI and
    pings it — isolates pymongo behaviour from raw socket behaviour inside
    the SAME isolate/request.
    """
    import os
    import socket
    import ssl
    import time

    results: dict = {}
    hosts = [
        "ac-sygfbaj-shard-00-00.vmiek8b.mongodb.net",
        "ac-sygfbaj-shard-00-01.vmiek8b.mongodb.net",
        "ac-sygfbaj-shard-00-02.vmiek8b.mongodb.net",
    ]
    try:
        import dns.resolver

        t0 = time.time()
        ans = dns.resolver.resolve(
            "_mongodb._tcp.cluster0.vmiek8b.mongodb.net", "SRV"
        )
        results["srv"] = {
            "ok": True,
            "ms": round((time.time() - t0) * 1000),
            "seeds": [str(r.target).rstrip(".") for r in ans],
        }
    except Exception as exc:
        results["srv"] = {"ok": False, "err": f"{type(exc).__name__}: {str(exc)[:150]}"}

    for h in hosts:
        entry: dict = {}
        t0 = time.time()
        try:
            infos = socket.getaddrinfo(h, 27017, socket.AF_INET)
            entry["dns"] = {
                "ok": True,
                "ms": round((time.time() - t0) * 1000),
                "ip": infos[0][4][0],
            }
        except Exception as exc:
            entry["dns"] = {"ok": False, "err": f"{type(exc).__name__}: {str(exc)[:150]}"}

        t0 = time.time()
        sock = None
        try:
            sock = socket.create_connection((h, 27017), timeout=15)
            entry["tcp27017"] = {"ok": True, "ms": round((time.time() - t0) * 1000)}
            t0 = time.time()
            ctx = ssl.create_default_context()
            try:
                ws = ctx.wrap_socket(sock, server_hostname=h)
                entry["tls"] = {"ok": True, "ms": round((time.time() - t0) * 1000)}
                ws.close()
                sock = None
            except Exception as exc:
                entry["tls"] = {"ok": False, "err": f"{type(exc).__name__}: {str(exc)[:150]}"}
        except Exception as exc:
            entry["tcp27017"] = {"ok": False, "err": f"{type(exc).__name__}: {str(exc)[:150]}"}
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        results[h] = entry

    # Control: plain TLS to 443 (same egress, different destination/port)
    t0 = time.time()
    sock = None
    try:
        sock = socket.create_connection(("api.github.com", 443), timeout=15)
        ctx = ssl.create_default_context()
        ws = ctx.wrap_socket(sock, server_hostname="api.github.com")
        results["control_tls443"] = {"ok": True, "ms": round((time.time() - t0) * 1000)}
        ws.close()
        sock = None
    except Exception as exc:
        results["control_tls443"] = {"ok": False, "err": f"{type(exc).__name__}: {str(exc)[:150]}"}
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    if deep:
        uri = os.environ.get("MONGODB_URI") or getattr(settings, "mongodb_uri", "")
        if uri:
            # pymongo deep test in THIS request's event loop
            for label, kwargs in (
                ("pymongo_default", {}),
                (
                    "pymongo_tuned",
                    {
                        "serverSelectionTimeoutMS": 15000,
                        "connectTimeoutMS": 15000,
                        "socketTimeoutMS": 15000,
                    },
                ),
            ):
                t0 = time.time()
                client = None
                try:
                    from pymongo.asynchronous.mongo_client import AsyncMongoClient

                    client = AsyncMongoClient(uri, **kwargs)
                    import asyncio

                    await asyncio.wait_for(
                        client.admin.command("ping"), timeout=20
                    )
                    results[label] = {"ok": True, "ms": round((time.time() - t0) * 1000)}
                except Exception as exc:
                    results[label] = {
                        "ok": False,
                        "ms": round((time.time() - t0) * 1000),
                        "err": f"{type(exc).__name__}: {str(exc)[:200]}",
                    }
                finally:
                    if client is not None:
                        try:
                            await client.close()
                        except Exception:
                            pass
        else:
            results["pymongo_default"] = {"ok": False, "err": "MONGODB_URI not set"}

    return results


# Serve compiled Vue frontend in production (when frontend/dist exists)
_frontend_dist = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "../../frontend/dist")
)

if os.path.exists(_frontend_dist):
    _assets_dir = os.path.join(_frontend_dist, "assets")
    if os.path.exists(_assets_dir):
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="static-assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_frontend(full_path: str):
        target = os.path.join(_frontend_dist, full_path)
        if full_path and os.path.isfile(target):
            return FileResponse(target)
        return FileResponse(os.path.join(_frontend_dist, "index.html"))
else:
    from fastapi.responses import JSONResponse

    @app.get("/", include_in_schema=False)
    async def health_root():
        return JSONResponse({"status": "ok", "ready": _app_ready, "msg": "Dzeck backend running — frontend not built yet"})
