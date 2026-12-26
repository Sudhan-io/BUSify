"""
conftest.py — shared pytest fixtures and isolated temp SQLite test database.

Configures DATABASE_URL and required auth/hash env vars BEFORE importing any
backend module so running pytest locally NEVER mutates the user's busify.db.
"""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pytest

_TEST_DB_DIR = Path(tempfile.mkdtemp(prefix="busify_pytest_"))
_TEST_DB_PATH = _TEST_DB_DIR / "test_busify.db"

# Always isolate tests to a disposable SQLite DB unless explicitly opted out.
if os.environ.get("BUSIFY_TEST_USE_EXTERNAL_DB") != "1":
    os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH.as_posix()}"

os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("JWT_SECRET", "pytest-jwt-secret-key-at-least-32-chars-long")
os.environ.setdefault("STUDENT_HASH_SALT", "pytest-student-hash-salt-value-1234")
os.environ.setdefault("TRANSPORT_OFFICER_PASSWORD", "pytest-officer-pass-123")
os.environ.setdefault("ADMIN_PASSWORD", "pytest-admin-pass-123")
os.environ.setdefault("ENABLE_OFFLINE_HAVERSINE_FALLBACK", "true")

from fastapi.testclient import TestClient  # noqa: E402

from backend.app.config import settings  # noqa: E402
from backend.app.database import Base, SessionLocal, engine  # noqa: E402
from backend.app.api.routes_buses import ensure_bus_columns  # noqa: E402
from backend.app.models.plan import ensure_plan_columns  # noqa: E402
from backend.app.models.institution import seed_default_institutions  # noqa: E402
from backend.app.core.data.synthetic_generator import (  # noqa: E402
    seed_buses,
    seed_calendar_and_demand,
    seed_registrations,
    seed_stops,
)
from backend.app.main import app  # noqa: E402


def _cleanup_test_db() -> None:
    try:
        engine.dispose()
    finally:
        shutil.rmtree(_TEST_DB_DIR, ignore_errors=True)


def _init_and_seed_test_db() -> None:
    """Create schema and deterministically seed the temp DB once per session."""
    Base.metadata.create_all(bind=engine)
    ensure_bus_columns()
    ensure_plan_columns()
    rng = np.random.default_rng(42)
    with SessionLocal() as db:
        seed_stops(db)
        seed_buses(db)
        seed_registrations(db, rng=rng)
        seed_calendar_and_demand(db, rng=rng)
        seed_default_institutions(db)


_init_and_seed_test_db()
atexit.register(_cleanup_test_db)


def pytest_sessionfinish(session, exitstatus):
    _cleanup_test_db()


@pytest.fixture(scope="session")
def client():
    return TestClient(app)


@pytest.fixture(scope="session")
def admin_headers(client):
    """Authorisation header for an Admin-role token, obtained via the real login route."""
    response = client.post(
        "/api/auth/token",
        json={"username": "admin", "password": settings.ADMIN_PASSWORD},
    )
    assert response.status_code == 200, (
        f"Admin login failed ({response.status_code}): {response.text}"
    )
    return {"Authorization": f"Bearer {response.json()['access_token']}"}
