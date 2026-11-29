import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app import logctx
from app.config import get_settings
from app.logging_config import configure_logging
from app.routers import admin, auth, dashboard, internal, tickets
from app.security import NotAuthenticated
from app.templating import templates

SESSION_MAX_AGE = 8 * 3600
logger = logging.getLogger("app.main")


def create_app() -> FastAPI:
    configure_logging()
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

    @app.middleware("http")
    async def request_log(request: Request, call_next):
        """Bind a request id, return it as X-Request-ID and log one line per request (SPEC 11.5)."""
        rid = uuid.uuid4().hex[:8]
        path = request.url.path
        quiet = path == "/healthz" or path.startswith("/static")
        started = time.perf_counter()
        status_code = 500
        with logctx.bind(request_id=rid):
            try:
                response = await call_next(request)
                status_code = response.status_code
                response.headers["X-Request-ID"] = rid
                return response
            finally:
                if not quiet:
                    session = request.scope.get("session") or {}
                    uid = session.get("user_id")
                    logger.info(
                        "request",
                        extra={
                            "event": "request", "method": request.method, "path": path,
                            "status_code": status_code,
                            "duration_ms": int((time.perf_counter() - started) * 1000),
                            **({"user_id": uid} if isinstance(uid, int) else {}),
                        },
                    )

    def _error_page(request: Request, status_code: int, heading: str, message: str) -> Response:
        # Static context only: no session, user or DB access, so this can never fail or leak details.
        if request.headers.get("HX-Request"):
            return Response(status_code=status_code)
        ctx = {"csrf_token": "", "user": None, "flash": None, "heading": heading, "message": message}
        return templates.TemplateResponse(request, "error.html", ctx, status_code=status_code)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404:
            return _error_page(request, 404, "Page not found", "That page does not exist, or you do not have access to it.")
        return await http_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def _server_error(request: Request, exc: Exception):
        # Log the traceback server-side only; the client gets a generic page.
        logger.error("unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
        return _error_page(request, 500, "Something went wrong", "An unexpected error occurred. Please try again in a moment.")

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
