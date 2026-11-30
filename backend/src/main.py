import asyncio
import contextlib
import pathlib
import sys
import typing

import fastapi
import loguru
import uvicorn
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from src.api.endpoints import router as api_endpoint_router
from src.api.routes.iclock import router as iclock_router
from src.api.routes.webhooks import router as webhooks_router
from src.config.manager import settings
from src.repository.events import dispose_db_connection, initialize_db_connection
from src.services import zkteco_protocol as zk
from src.services.access import run_access_maintenance_loop
from src.services.booking_prefill import run_prefill_cleanup_loop

_logging_configured = False


def configure_logging() -> None:
    """Replace loguru's default handler once; diagnose=False so tracebacks never dump local variables (photos)."""
    global _logging_configured
    if _logging_configured:
        return
    _logging_configured = True
    with contextlib.suppress(ValueError):  # default handler (id 0) already removed
        loguru.logger.remove(0)
    loguru.logger.add(sys.stderr, level="DEBUG", backtrace=True, diagnose=False)


@contextlib.asynccontextmanager
async def lifespan(app: fastapi.FastAPI) -> typing.AsyncIterator[None]:
    configure_logging()
    zk.parse_allowlist(settings.ICLOCK_ALLOWED_IPS)  # fail fast on a malformed entry
    if not settings.ICLOCK_ALLOWED_IPS.strip():
        loguru.logger.warning("ICLOCK_ALLOWED_IPS is empty: /iclock/* accepts requests from any IP.")
    await initialize_db_connection(backend_app=app)
    cleanup_task = asyncio.create_task(run_prefill_cleanup_loop())
    access_task = asyncio.create_task(run_access_maintenance_loop())
    try:
        yield
    finally:
        cleanup_task.cancel()
        access_task.cancel()
        await dispose_db_connection(backend_app=app)


def initialize_backend_application() -> fastapi.FastAPI:
    app = fastapi.FastAPI(lifespan=lifespan, **settings.set_backend_app_attributes)  # type: ignore

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.ALLOWED_ORIGINS,
        allow_credentials=settings.IS_ALLOWED_CREDENTIALS,
        allow_methods=settings.ALLOWED_METHODS,
        allow_headers=settings.ALLOWED_HEADERS,
    )

    app.include_router(router=api_endpoint_router, prefix=settings.API_PREFIX)
    # Mounted at the root, not under /api: the URL registered in the ApiPay dashboard
    # is https://api.dopsy.kz/webhooks/apipay, matching the path on the bot side.
    app.include_router(router=webhooks_router)
    # Device-facing PUSH protocol: no user auth (SN allowlist instead), so it lives outside /api.
    app.include_router(router=iclock_router)

    media_directory = pathlib.Path(__file__).resolve().parent.parent / "media"
    media_directory.mkdir(exist_ok=True)
    app.mount("/media", StaticFiles(directory=media_directory), name="media")

    return app


backend_app: fastapi.FastAPI = initialize_backend_application()

if __name__ == "__main__":
    uvicorn.run(
        app="main:backend_app",
        host=settings.SERVER_HOST,
        port=settings.SERVER_PORT,
        reload=settings.DEBUG,
        workers=settings.SERVER_WORKERS,
        log_level=settings.LOGGING_LEVEL,
    )
