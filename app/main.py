import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.config import get_settings
from app.routers import admin, auth, dashboard, internal, tickets
from app.security import NotAuthenticated

SESSION_MAX_AGE = 8 * 3600
logger = logging.getLogger("app.main")


def create_app() -> FastAPI:
    settings = get_settings()
    secret = settings.SECRET_KEY.get_secret_value()
    is_prod = settings.APP_ENV != "dev"  # fail closed: anything that is not dev gets prod rules
    if is_prod and (secret == "change-me" or len(secret) < 32):
        raise RuntimeError("SECRET_KEY must be a random value of 32+ characters when APP_ENV=prod")
    tick = settings.INTERNAL_TICK_TOKEN.get_secret_value()
    if is_prod and (tick == "change-me" or len(tick) < 16):
        raise RuntimeError("INTERNAL_TICK_TOKEN must be a random value of 16+ characters when APP_ENV=prod")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # In-process scheduler only when asked for (needs exactly one uvicorn worker).
        # POST /internal/tick works either way.
        scheduler = None
        if settings.SCHEDULER_ENABLED:
            from app.scheduler import build_scheduler

            scheduler = build_scheduler(settings)
            scheduler.start()
            app.state.scheduler = scheduler
            logger.info("scheduler started")
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)

    docs = {"docs_url": None, "redoc_url": None, "openapi_url": None} if is_prod else {}
    app = FastAPI(title="Email Ticketing System", lifespan=lifespan, **docs)
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        https_only=is_prod,
        same_site="lax",
        max_age=SESSION_MAX_AGE,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @app.exception_handler(NotAuthenticated)
    async def _not_authenticated(request: Request, exc: NotAuthenticated):
        if request.headers.get("HX-Request"):
            return Response(status_code=401, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=303)

    static_dir = Path(__file__).resolve().parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    app.include_router(internal.router)
    app.include_router(auth.router)
    app.include_router(dashboard.router)
    app.include_router(tickets.router)
    app.include_router(admin.router)
    if settings.APP_ENV == "dev":
        app.include_router(internal.dev_router)
    return app


app = create_app()
