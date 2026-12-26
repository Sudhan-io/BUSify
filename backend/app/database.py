import logging
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker, declarative_base
from backend.app.config import settings

logger = logging.getLogger(__name__)

_IS_SQLITE = settings.DATABASE_URL.lower().startswith("sqlite")

# Configure SQLite or PostgreSQL engine
connect_args = {}
if _IS_SQLITE:
    connect_args = {
        "check_same_thread": False,
        "timeout": 30,  # Prevent immediate 'database is locked' errors under concurrent writes
    }

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True,
    echo=False
)

@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    """Enforces relational foreign keys and WAL concurrency on SQLite connections."""
    if _IS_SQLITE:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
            except Exception as exc:
                logger.warning("Failed to enable SQLite WAL journal mode: %s", exc)
        finally:
            cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

def get_db():
    """Dependency for obtaining database sessions."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
