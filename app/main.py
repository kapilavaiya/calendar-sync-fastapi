import asyncio
import logging
from contextlib import asynccontextmanager, suppress

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import auth, events, instances
from app.config import Settings
from app.database import upgrade_database
from app.dependencies import DB, CurrentAccount, GoogleClient
from app.google import Google, GoogleError
from app.models import Account
from app.schemas import SyncStatus
from app.sync import poll, synchronize

logger = logging.getLogger("uvicorn.error.calendar")


def create_app(
    settings: Settings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    run_worker: bool = True,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or Settings()
        await asyncio.to_thread(upgrade_database, config.database_url)
        engine = create_async_engine(config.database_url, pool_pre_ping=True, hide_parameters=True)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        app.state.sessions = sessions
        try:
            if not config.google_configured:
                logger.warning(
                    "Google sign-in and sync are disabled. Set GOOGLE_CLIENT_ID and "
                    "GOOGLE_CLIENT_SECRET in .env and restart the API."
                )
                app.state.google = None
                yield
                return
            async with httpx.AsyncClient(transport=transport, timeout=15) as http:
                google = Google(config, http)
                app.state.google = google
                worker = None
                if run_worker:
                    worker = asyncio.create_task(poll(sessions, google), name="calendar-poll")
                    logger.info(
                        "Calendar polling enabled, interval=%ds", config.sync_interval_seconds
                    )
                try:
                    yield
                finally:
                    if worker:
                        worker.cancel()
                        with suppress(asyncio.CancelledError):
                            await worker
        finally:
            await engine.dispose()

    api = FastAPI(
        title="Calendar Sync",
        description=(
            "Open /auth/google in a browser, then paste the returned access_token "
            "into Authorize. Event reads use the local PostgreSQL snapshot."
        ),
        lifespan=lifespan,
    )
    api.include_router(auth.router)
    api.include_router(events.router)
    api.include_router(instances.router)

    @api.exception_handler(GoogleError)
    async def google_error(request: Request, exc: GoogleError) -> JSONResponse:
        logger.warning("Google request failed, method=%s status=%d", request.method, exc.status)
        return JSONResponse(status_code=exc.status, content={"detail": str(exc)})

    @api.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        # Avoid logging SQL parameters, calendar content, credentials or callback URLs.
        logger.error(
            "Database operation failed, method=%s error=%s", request.method, type(exc).__name__
        )
        return JSONResponse(
            status_code=503,
            content={"detail": "Database error. Check sync status before retrying writes."},
        )

    @api.get("/health")
    async def health(request: Request, db: DB) -> dict[str, str]:
        await db.execute(select(Account.id).limit(1))
        if request.app.state.google is None:
            return {"status": "degraded", "database": "ok", "google": "credentials missing"}
        return {"status": "ok"}

    @api.get("/sync", tags=["Sync"])
    async def sync_status(account: CurrentAccount) -> SyncStatus:
        return SyncStatus.model_validate(account)

    @api.post("/sync", tags=["Sync"])
    async def sync_now(db: DB, account: CurrentAccount, google: GoogleClient) -> SyncStatus:
        """Pull changes immediately using the same logic as the background worker."""
        try:
            await synchronize(db, account, google)
        except GoogleError:
            await db.commit()  # Persist the next retry, without partial event changes.
            raise
        await db.commit()
        return SyncStatus.model_validate(account)

    return api


app = create_app()
