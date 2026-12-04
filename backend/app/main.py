"""FastAPI entrypoint: app wiring, health checks and the realtime WebSocket."""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app import __version__, media, realtime
from app.agent.jobs import VideoJobs
from app.agent.tools import builtin_registry
from app.api import (
    account_routes,
    api_routes,
    schedule_routes,
    usage_routes,
    sso_routes,
    approval_routes,
    skill_routes,
    org_routes,
    audit_routes,
    auth_routes,
    connection_routes,
    document_routes,
    help_routes,
    recording_routes,
    settings_routes,
)
from app.config import get_settings
from app.connectors.manager import CONNECTORS, ConnectorManager
from app.cloud.service import CloudService
from app.apis.service import ApiService
from app.dbs.service import DatabaseService
from app.docs.service import DocumentService
from app.usage import UsageRecorder
from app.mailer import Mailer
from app.migrations import run_migrations
from app.connectors.oauth import OAuthFlows
from app.db import Database
from app.router.modality_router import ModalityRouter
from app.agent.parked import run_parked
from app.security.accounts import AccountService
from app.security.orgs import OrgService
from app.skills import SkillRegistry
from app.finance.records import InvoiceRecords
from app.sso.accounts import SsoAccounts
from app.sso.oidc import OidcClient
from app.schedule.service import Scheduler
from app.schedule.wiring import wire as wire_scheduler
from app.sovereignty.service import SovereigntyService
from app.security.audit import AuditTrail, FileSink, SyslogSink, WebhookSink
from app.security.auth import SessionSigner
from app.security.guardrails import Guardrails
from app.security.ratelimit import FailureLimiter, HitLimiter
from app.security.vault import Vault

log = logging.getLogger("assistant")


async def _run_schedule(scheduler: Scheduler) -> None:
    """Publish scheduled posts when their time comes."""
    while True:
        try:
            await scheduler.run_due()
        except Exception:
            log.warning("Scheduler pass failed", exc_info=True)
        await asyncio.sleep(20)


async def _sweep_approvals(guardrails: Guardrails) -> None:
    """Expire approvals that ran out of time, so they leave the inbox and are recorded."""
    while True:
        await asyncio.sleep(30)
        try:
            await guardrails.sweep()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Approval sweep failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    missing = settings.missing_core_secrets()
    if missing:
        raise RuntimeError(
            f"Missing required settings: {', '.join(missing)}. "
            "Run ./setup.sh (or setup.bat) to generate them in .env."
        )

    db = Database(settings)
    await db.create_all()
    await run_migrations(db, settings)

    app.state.settings = settings
    app.state.db = db
    app.state.vault = Vault(settings.vault_key)
    app.state.signer = SessionSigner(settings)
    app.state.mailer = Mailer(settings)
    app.state.accounts = AccountService(settings, db.sessionmaker)
    app.state.orgs = OrgService(settings, db.sessionmaker)
    app.state.sovereignty = SovereigntyService(app.state.vault, db.sessionmaker)
    app.state.invoices = InvoiceRecords(db.sessionmaker, app.state.orgs)
    app.state.oidc = OidcClient(settings)
    app.state.sso = SsoAccounts(settings, db.sessionmaker, app.state.accounts, app.state.orgs)
    app.state.scheduler = Scheduler(db.sessionmaker, app.state.vault)
    await app.state.orgs.backfill()
    app.state.login_limiter = FailureLimiter(max_failures=8, window_s=600)  # wrong keys per client
    app.state.mail_limiter = HitLimiter(limit=5, window_s=3600)  # emails sent per client / account per hour
    app.state.photo_limiter = HitLimiter(limit=15, window_s=3600)
    app.state.sso_limiter = HitLimiter(limit=30, window_s=600)  # sign-ins started per client
    file_sink = FileSink(settings.data_dir / "audit")
    extra_sinks: list = []
    if settings.audit_webhook_url:
        extra_sinks.append(WebhookSink(settings.audit_webhook_url, settings.audit_webhook_secret))
    if settings.audit_syslog:
        extra_sinks.append(SyslogSink(settings.audit_syslog))
    trail = AuditTrail(db.sessionmaker, settings.app_secret, extra_sinks, file_sink)
    app.state.guardrails = Guardrails(
        db.sessionmaker,
        approval_timeout_seconds=settings.approval_timeout_seconds,
        mutating_actions_per_hour=settings.mutating_actions_per_hour,
        approval_ttl_seconds=settings.approval_ttl_seconds,
        vault=app.state.vault,
        trail=trail,
        orgs=app.state.orgs,
    )
    app.state.usage = UsageRecorder(db.sessionmaker)
    app.state.router = ModalityRouter(settings, app.state.vault, db.sessionmaker, app.state.usage)
    app.state.tools = builtin_registry()
    app.state.guardrails.register(*app.state.tools.policies())
    app.state.skills = SkillRegistry(
        settings.data_dir,
        known_tools=frozenset(app.state.tools.names() | {n for c in CONNECTORS.values() for n in c.tools}),
        known_scopes=frozenset(app.state.tools.scopes() | set(CONNECTORS) | {"help", "media", "documents", "database", "cloud"}),
    )
    app.state.hub = realtime.Hub()
    guardrails = app.state.guardrails
    guardrails.notify = app.state.hub.broadcast  # tell every device when an approval is decided or runs
    guardrails.executor = lambda uid, tool, args: run_parked(app.state, uid, tool, args)
    app.state.media = media.MediaStore(settings.data_dir / "media")
    app.state.video_jobs = VideoJobs(app.state.media, app.state.hub.broadcast)
    app.state.docs = DocumentService(
        db.sessionmaker, app.state.router, settings.data_dir / "documents", contextual=settings.docs_contextual
    )
    app.state.dbs = DatabaseService(app.state.vault, db.sessionmaker)
    app.state.apis = ApiService(app.state.vault, db.sessionmaker, settings)
    app.state.cloud = CloudService(
        settings.public_url, app.state.vault, db.sessionmaker, app.state.docs, schedule=settings.connectors_enabled
    )
    app.state.oauth = OAuthFlows(settings, app.state.vault, db.sessionmaker)
    app.state.connectors = ConnectorManager(settings.connectors_dir, app.state.vault, db.sessionmaker, app.state.oauth)
    await guardrails.startup()  # seal older audit entries; park approvals left by the previous run
    sweeper = asyncio.create_task(_sweep_approvals(guardrails))
    wire_scheduler(app.state.scheduler, app.state)
    await app.state.scheduler.recover()  # a post cut off by a restart is reported, never sent again
    poster = asyncio.create_task(_run_schedule(app.state.scheduler))
    await app.state.docs.start()
    await app.state.cloud.start()
    if settings.connectors_enabled:
        await app.state.connectors.start(app.state.tools, app.state.guardrails)
    log.info("Assistant backend %s ready (db=%s)", __version__, "sqlite" if db.is_sqlite else "sql")
    try:
        yield
    finally:
        sweeper.cancel()
        poster.cancel()
        await asyncio.gather(sweeper, poster, return_exceptions=True)
        await trail.aclose()
        await app.state.cloud.aclose()
        await app.state.dbs.aclose()
        await app.state.docs.aclose()
        await app.state.connectors.aclose()
        await app.state.video_jobs.aclose()
        await app.state.router.aclose()
        await app.state.usage.flush()
        await db.dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="EphimerAI Agentic Engine", version=__version__, lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(RuntimeError)
    async def runtime_error_handler(_: Request, exc: RuntimeError) -> JSONResponse:
        log.exception("Unhandled runtime error")
        return JSONResponse({"detail": str(exc)}, status_code=500)

    @app.get("/health", tags=["health"])
    async def health() -> dict:
        return {"status": "ok", "version": __version__}

    @app.get("/api/health/ready", tags=["health"])
    async def ready(request: Request) -> dict:
        async with request.app.state.db.sessionmaker() as db:
            await db.execute(text("SELECT 1"))
        return {"status": "ready"}

    app.include_router(auth_routes.router)
    app.include_router(account_routes.router)
    app.include_router(auth_routes.connectors_router)
    app.include_router(settings_routes.router)
    app.include_router(approval_routes.router)
    app.include_router(org_routes.router)
    app.include_router(api_routes.router)
    app.include_router(schedule_routes.router)
    app.include_router(usage_routes.router)
    app.include_router(sso_routes.router)
    app.include_router(skill_routes.router)
    app.include_router(audit_routes.router)
    app.include_router(connection_routes.router)
    app.include_router(document_routes.router)
    app.include_router(recording_routes.router)
    app.include_router(help_routes.router)
    app.include_router(media.router)
    app.include_router(realtime.router)

    # Serve the static PWA build last so API/WS routes take precedence (native mode).
    dist = settings.frontend_dist_path
    if dist is not None:
        app.mount("/", StaticFiles(directory=dist, html=True), name="frontend")

    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = create_app()
