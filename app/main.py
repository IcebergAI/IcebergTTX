import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings, validate_settings
from app.database import run_migrations
from app.logging_config import configure_logging
from app.middleware import (
    AuditContextMiddleware,
    CSRFOriginMiddleware,
    SecurityHeadersMiddleware,
)
from app.models import (  # noqa: F401
    assessment,
    audit,
    audit_settings,
    auth_token,
    communication,
    email_settings,
    exercise,
    general_settings,
    improvement,
    inject,
    inject_comment,
    launch_snapshot,
    llm_settings,
    preparation,
    proxy_settings,
    rate_limit,
    report_summary,
    response,
    scenario,
    suggested_inject,
    user,
)
from app.routers import (
    audit as audit_router,
)
from app.routers import (
    auth,
    communications,
    effective_config,
    exercises,
    general,
    health,
    improvements,
    inject_comments,
    injects,
    llm,
    oidc,
    responses,
    scenarios,
    suggested_injects,
    ui,
    users,
    ws,
)
from app.routers import (
    email as email_router,
)
from app.routers import (
    oidc_settings as oidc_settings_router,
)
from app.routers import (
    preparation as preparation_router,
)
from app.routers import (
    proxy as proxy_router,
)
from app.routers import (
    settings as settings_router,
)
from app.routers.ui import UIRedirect
from app.services import audit_service, background
from app.services.ws_manager import heartbeat_task

logger = logging.getLogger("iceberg_ttx")


async def _load_siem_config() -> None:
    """Load the AuditSettings singleton into the SIEM in-memory cache (#24).

    Best-effort: a failure here must not block startup — the cache defaults to
    disabled (no forwarding) until an admin enables it.
    """
    try:
        from sqlmodel.ext.asyncio.session import AsyncSession

        from app.database import engine
        from app.services import audit_settings_service

        async with AsyncSession(engine) as session:
            await audit_settings_service.refresh_cache(session)
    except Exception:
        logger.exception("failed to load SIEM audit config; forwarding stays disabled")


async def _load_proxy_config() -> None:
    """Load the ProxySettings singleton into the outbound-proxy cache (#97).

    Best-effort: a failure here must not block startup — the cache stays unloaded,
    and every call site then passes no proxy kwargs, i.e. httpx's pre-feature
    default (``trust_env=True``, honouring any ambient HTTPS_PROXY).
    """
    try:
        from sqlmodel.ext.asyncio.session import AsyncSession

        from app.database import engine
        from app.services import proxy_settings_service

        async with AsyncSession(engine) as session:
            await proxy_settings_service.refresh_cache(session)
    except Exception:
        logger.exception("failed to load outbound proxy config; using httpx defaults")


async def _load_email_config() -> None:
    """Load runtime email settings; env fallback remains active if loading fails."""
    try:
        from sqlmodel.ext.asyncio.session import AsyncSession

        from app.database import engine
        from app.services import email_settings_service

        async with AsyncSession(engine) as session:
            await email_settings_service.refresh_cache(session)
    except Exception:
        logger.exception("failed to load email config; using environment defaults")


async def _load_general_config() -> None:
    """Load runtime general settings; env fallback remains active if loading fails."""
    try:
        from sqlmodel.ext.asyncio.session import AsyncSession

        from app.database import engine
        from app.services import general_settings_service

        async with AsyncSession(engine) as session:
            await general_settings_service.refresh_cache(session)
    except Exception:
        logger.exception("failed to load general config; using environment defaults")


async def _load_llm_config() -> None:
    """Load runtime LLM routing; environment values remain the pre-load fallback."""
    try:
        from sqlmodel.ext.asyncio.session import AsyncSession

        from app.database import engine
        from app.services import llm_settings_service

        async with AsyncSession(engine) as session:
            await llm_settings_service.refresh_cache(session)
    except Exception:
        logger.exception("failed to load LLM config; using environment defaults")


async def _load_oidc_config() -> None:
    """Load authoritative OIDC routing before Authlib registration."""
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.database import engine
    from app.services import oidc_settings_service
    async with AsyncSession(engine) as session:
        await oidc_settings_service.refresh_cache(session)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    validate_settings()
    await run_migrations()
    # Must precede OIDC registration and any outbound call: the OIDC providers bake
    # the resolved proxy into their Authlib client at registration time (#97). Move
    # this below register_providers() and OIDC silently loses proxying.
    await _load_proxy_config()
    await _load_siem_config()
    await _load_email_config()
    await _load_general_config()
    await _load_llm_config()
    await _load_oidc_config()
    # Register enabled OIDC providers with Authlib (#25). Idempotent; the routes
    # also register lazily so this is a no-op fast path under the test transport.
    from app.services.oidc import service as oidc_service

    oidc_service.register_providers()
    # Subscribe to the cross-replica bus, so a config saved on another replica lands in
    # this one's caches (#213). Started after the loaders above: the first connect has
    # nothing to recover, and connecting is deliberately not awaited to completion —
    # a database blip must not stop a replica from serving what it already can.
    from app.services import config_sync, ws_relay
    from app.services.pg_listener import listener

    config_sync.install()
    ws_relay.install()
    await listener.start()
    # Run a queue worker in this replica, so a single container is still the whole
    # deployment (#213). Schedules are durable jobs now, so nothing has to be rehydrated
    # from memory; reconcile_release_jobs is a safety net that also carries over
    # exercises which were running under a build that kept its timers in a dict.
    from app.services import task_queue
    from app.services.schedule_service import reconcile_release_jobs

    await task_queue.start_worker()
    await reconcile_release_jobs()
    audit_service.emit("app.startup", severity="info")
    task = asyncio.create_task(heartbeat_task())
    yield
    # Graceful teardown (#250), strictly ordered:
    # 1. Record app.shutdown FIRST, while the loop is still live, so its audit-persist and
    #    SIEM-forward tasks are spawned in time to join the drain below instead of being
    #    abandoned into a dying loop (which reliably lost the shutdown record to stdout).
    audit_service.emit("app.shutdown", severity="info")
    # 2. Stop the socket heartbeat and await its cancellation. It is a bare create_task,
    #    so background.drain below never sees it — dropping this leaves a task holding a
    #    pooled connection when engine.dispose() runs. It must also come *before* the
    #    drain: its own audit events spawn persist/forward children that are drainable,
    #    so cancelling first means they are drained, not abandoned (as in step 1).
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    # 3. Stop the queue worker, letting a running job finish within a bounded grace.
    #    A job killed here is not lost: it stays *doing* until retry_stalled_jobs
    #    returns it to the queue, and every task is safe to run twice (#213).
    await task_queue.stop_worker()
    # 4. Unsubscribe from the bus (#213). Same reasoning: a handler mid-refresh is
    #    holding a pooled connection, and nothing arriving now can be acted on by a
    #    replica that is going away.
    await listener.stop()
    # 5. Drain in-flight background work (mail, audit persist, SIEM forward) in one
    #    bounded, converging pass — the drain re-collects the task set after each wait,
    #    so audit and SIEM writes spawned *by* the work above are drained too rather
    #    than disposed out from under (see background.drain).
    await background.drain()
    # 6. Close the asyncpg pool cleanly so Postgres doesn't log unexpected EOFs on deploy.
    from app.database import engine

    await engine.dispose()


app = FastAPI(title="IcebergTTX", lifespan=lifespan)

# add_middleware wraps outermost-last. Order (outer → inner):
#   AuditContext → SecurityHeaders → CSRF → Session.
# Audit context must be outermost so blocked requests are still attributable;
# SecurityHeaders wraps CSRF so even CSRF-blocked 403s carry the security headers.
# SessionMiddleware (#25) is innermost — it backs Authlib's transient OIDC handshake
# state (state/nonce/PKCE verifier). It only sets a cookie during a login handshake;
# same_site=lax so the cookie survives the top-level redirect back from the IdP.
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    session_cookie="dt_oidc_session",
    same_site="lax",
    https_only=settings.cookies_secure,
    max_age=600,
)
app.add_middleware(CSRFOriginMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(AuditContextMiddleware)


@app.exception_handler(UIRedirect)
async def ui_redirect_handler(request: Request, exc: UIRedirect) -> RedirectResponse:
    return RedirectResponse(exc.url)


@app.exception_handler(RequestValidationError)
async def request_validation_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Return useful validation locations without reflecting attacker-controlled values.

    FastAPI includes each rejected ``input`` in its default 422 response. That can
    reflect passwords, tokens, or other secrets supplied to forbidden fields, so
    retain the structured error while removing raw inputs from every entry.
    """
    errors = [
        {key: value for key, value in error.items() if key not in {"input", "ctx"}}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    audit_service.emit(
        "app.error",
        result="fail",
        reason=type(exc).__name__,
        severity="critical",
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected error occurred"},
    )

app.mount("/static", StaticFiles(directory="static"), name="static")

# UI routes first so literal paths like /scenarios/new are matched before
# parameterised API routes like /api/scenarios/{id}
app.include_router(ui.router)

# All JSON API routes prefixed with /api to avoid path conflicts with UI routes
app.include_router(auth.router, prefix="/api")
app.include_router(oidc.router, prefix="/api")
app.include_router(audit_router.router, prefix="/api")
app.include_router(email_router.router, prefix="/api")
app.include_router(general.router, prefix="/api")
app.include_router(effective_config.router, prefix="/api")
app.include_router(llm.router, prefix="/api")
app.include_router(oidc_settings_router.router, prefix="/api")
app.include_router(proxy_router.router, prefix="/api")
app.include_router(users.router, prefix="/api")
app.include_router(scenarios.router, prefix="/api")
app.include_router(settings_router.router, prefix="/api")
app.include_router(exercises.router, prefix="/api")
app.include_router(improvements.router, prefix="/api")
app.include_router(preparation_router.router, prefix="/api")
app.include_router(injects.router, prefix="/api")
app.include_router(inject_comments.router, prefix="/api")
app.include_router(responses.router, prefix="/api")
app.include_router(suggested_injects.router, prefix="/api")
app.include_router(communications.router, prefix="/api")
app.include_router(ws.router)
app.include_router(health.router)
