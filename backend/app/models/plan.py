import logging
from datetime import datetime, timezone
from sqlalchemy import Column, Integer, String, Text, ForeignKey, DateTime, UniqueConstraint, inspect, text
from backend.app.database import Base, engine

logger = logging.getLogger(__name__)


class Plan(Base):
    """Daily optimized bus allocation and route sequence plan."""
    __tablename__ = "plans"
    __table_args__ = (
        UniqueConstraint("date", "slot", "bus_id", name="uq_plans_date_slot_bus"),
    )

    plan_id = Column(Integer, primary_key=True, autoincrement=True)
    date = Column(String(10), index=True, nullable=False)
    slot = Column(String(16), default="morning", nullable=False)
    bus_id = Column(String(32), ForeignKey("buses.bus_id"), nullable=False)
    area_id = Column(String(32), nullable=False)
    scenario = Column(String(32), default="REGULAR", nullable=True)
    status = Column(String(32), default="APPROVED", nullable=True)
    total_riders = Column(Integer, default=0, nullable=True)
    approved_by = Column(String(100), nullable=True)
    route_json = Column(Text, nullable=False)  # JSON-encoded ordered stops and times
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        return {
            "plan_id": self.plan_id,
            "date": self.date,
            "slot": self.slot,
            "bus_id": self.bus_id,
            "area_id": self.area_id,
            "scenario": getattr(self, "scenario", None) or "REGULAR",
            "status": getattr(self, "status", None) or "APPROVED",
            "total_riders": getattr(self, "total_riders", 0) or 0,
            "approved_by": getattr(self, "approved_by", None),
            "route_json": self.route_json,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


def ensure_plan_columns():
    """Ensure optional plan management columns exist across SQLite and PostgreSQL."""
    try:
        inspector = inspect(engine)
        if not inspector.has_table("plans"):
            return
        existing_cols = {col["name"] for col in inspector.get_columns("plans")}
        new_cols = [
            ("scenario", "VARCHAR(32) DEFAULT 'REGULAR'"),
            ("status", "VARCHAR(32) DEFAULT 'APPROVED'"),
            ("total_riders", "INTEGER DEFAULT 0"),
            ("approved_by", "VARCHAR(100)"),
        ]
        with engine.begin() as conn:
            for col_name, col_def in new_cols:
                if col_name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE plans ADD COLUMN {col_name} {col_def}"))
                    logger.info("Added missing column plans.%s", col_name)
    except Exception as exc:
        logger.warning("Plan column migration check failed: %s", exc)


_ensure_plan_columns = ensure_plan_columns
