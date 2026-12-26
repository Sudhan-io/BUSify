import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from backend.app.config import settings
from backend.app.api import api_router
from backend.app.auth.routes_auth import router as auth_router
from backend.app.database import engine, Base, SessionLocal
from backend.app.api.routes_buses import ensure_bus_columns
from backend.app.models.plan import ensure_plan_columns
from backend.app.models.institution import seed_default_institutions
import backend.app.models  # noqa: F401 — registers all models with Base.metadata

logger = logging.getLogger(__name__)
_IS_PRODUCTION = (settings.ENVIRONMENT or "development").strip().lower() == "production"


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if _IS_PRODUCTION:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if not request.url.path.startswith(("/docs", "/redoc", "/openapi.json")):
            connect_src = "'self'" if _IS_PRODUCTION else "'self' http://localhost:* http://127.0.0.1:* ws://localhost:* ws://127.0.0.1:*"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "img-src 'self' data: https://*.basemaps.cartocdn.com https://*.tile.openstreetmap.org https://unpkg.com; "
                "script-src 'self'; "
                "style-src 'self' 'unsafe-inline'; "
                f"connect-src {connect_src}; "
                "frame-ancestors 'none'"
            )
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Ensures database tables, columns, and default institutions are initialized
    cleanly inside the server lifecycle.
    """
    Base.metadata.create_all(bind=engine)
    ensure_bus_columns()
    ensure_plan_columns()
    with SessionLocal() as init_db:
        seed_default_institutions(init_db)
    yield


app = FastAPI(
    title=settings.PROJECT_NAME,
    description=(
        "Intelligent Demand-Aware Bus Fleet Allocation & Capacitated Routing Platform "
        "for VSB Engineering College, Karudayampalayam, Karur."
    ),
    version=settings.VERSION,
    docs_url=None if _IS_PRODUCTION else "/docs",
    redoc_url=None if _IS_PRODUCTION else "/redoc",
    openapi_url=None if _IS_PRODUCTION else "/openapi.json",
    lifespan=lifespan,
)


app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

app.include_router(auth_router, prefix=settings.API_PREFIX)
app.include_router(api_router, prefix=settings.API_PREFIX)


@app.get("/", tags=["System Root"])
def root_endpoint():
    """System welcome and operational metadata."""
    payload = {
        "platform": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "api_prefix": settings.API_PREFIX,
        "status": "OPERATIONAL",
    }
    if not _IS_PRODUCTION:
        payload["docs_url"] = "/docs"
    return payload


@app.get("/api/health", tags=["System Root"])
def health_check():
    """Minimal operational health probe checking DB connectivity."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok"}
    except Exception as exc:
        logger.error("Health check database probe failed: %s", exc)
        return JSONResponse(status_code=503, content={"status": "error"})

