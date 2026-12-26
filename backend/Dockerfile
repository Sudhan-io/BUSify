# Multi-stage build: install/compile dependencies in builder, keep runtime slim
FROM python:3.12-slim AS builder

WORKDIR /app

# Build-time compilers only (excluded from final runtime image)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# Runtime stage
FROM python:3.12-slim

WORKDIR /app

# Runtime-only dependency for container healthcheck
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy installed Python packages from builder (no gcc/g++ in runtime image)
COPY --from=builder /install /usr/local

# Create unprivileged user and persistent data directory
RUN groupadd --system appuser \
    && useradd --system --gid appuser --home-dir /app --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app/data

# Copy application source owned by appuser
COPY --chown=appuser:appuser backend/ ./backend/

# Default SQLite path matches docker-compose volume (override DATABASE_URL in .env for PostgreSQL).
# Default to 1 Gunicorn worker for SQLite safety; raise GUNICORN_WORKERS only with PostgreSQL.
ENV DATABASE_URL="sqlite:////app/data/busify.db" \
    GUNICORN_WORKERS="1" \
    PYTHONPATH="/app" \
    PYTHONDONTWRITEBYTECODE="1" \
    PYTHONUNBUFFERED="1"

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

# Initialize schema idempotently at runtime (never bake secrets or hashed IDs into build layers).
# Synthetic demo data is seeded only when SEED_DEMO_DATA=true.
CMD ["sh", "-c", "python -c 'from backend.app.database import Base, engine; import backend.app.models; Base.metadata.create_all(bind=engine)' && if [ \"${SEED_DEMO_DATA:-false}\" = \"true\" ]; then python -m backend.app.core.data.synthetic_generator; fi && exec gunicorn backend.app.main:app --worker-class uvicorn.workers.UvicornWorker --workers \"${GUNICORN_WORKERS:-1}\" --bind 0.0.0.0:8000 --timeout 120 --log-level info --access-logfile - --error-logfile -"]
