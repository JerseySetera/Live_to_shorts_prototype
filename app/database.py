"""SQLite engine / session setup (local file only).

The prototype predates the live-selling clip engine, so an existing
``data/live_to_shorts.db`` already has the old tables. SQLAlchemy's
``create_all`` only creates missing *tables*; it never adds new columns to a
table that already exists. The small, explicit migration list below keeps an
existing local database usable without asking the operator to delete it.
"""

from __future__ import annotations

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app import config


class Base(DeclarativeBase):
    """Declarative base for every local table."""


engine = create_engine(
    config.DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30},
    future=True,
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)

# ------------------------------------------------------------- migrations ----
# (table, column, SQLite column definition). Keep these additive and
# idempotent: adding a column that already exists is skipped by the inspector.
_ADDED_COLUMNS: list[tuple[str, str, str]] = [
    ("projects", "platform", "VARCHAR(60) NOT NULL DEFAULT 'TikTok Live'"),
    ("projects", "layout_default", "VARCHAR(20) NOT NULL DEFAULT 'crop'"),
    ("projects", "target_clip_count", "INTEGER NOT NULL DEFAULT 10"),
    ("projects", "chat_path", "TEXT NOT NULL DEFAULT ''"),
    ("projects", "chat_count", "INTEGER NOT NULL DEFAULT 0"),
    ("projects", "analysis_path", "TEXT NOT NULL DEFAULT ''"),
    ("projects", "analysis_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("projects", "analysis_updated_at", "DATETIME"),
    ("clips", "hashtags", "TEXT NOT NULL DEFAULT ''"),
    ("clips", "layout", "VARCHAR(20) NOT NULL DEFAULT 'crop'"),
    ("clips", "score", "FLOAT NOT NULL DEFAULT 0"),
    ("clips", "score_breakdown_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("clips", "signal_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("clips", "product_id", "INTEGER"),
    ("clips", "product_name", "VARCHAR(160) NOT NULL DEFAULT ''"),
    ("clips", "price_text", "VARCHAR(80) NOT NULL DEFAULT ''"),
    ("clips", "offer_text", "VARCHAR(160) NOT NULL DEFAULT ''"),
    ("clips", "badge_text", "VARCHAR(120) NOT NULL DEFAULT ''"),
    ("clips", "chat_evidence", "TEXT NOT NULL DEFAULT ''"),
    ("processing_jobs", "heartbeat_at", "DATETIME"),
    ("clips", "remove_pauses", "BOOLEAN NOT NULL DEFAULT 1"),
    ("clips", "caption_preset", "VARCHAR(30) NOT NULL DEFAULT ''"),
    ("clips", "rendered_duration", "FLOAT NOT NULL DEFAULT 0"),
    ("clips", "rendered_price", "VARCHAR(80) NOT NULL DEFAULT ''"),
    ("clients", "handle", "VARCHAR(80) NOT NULL DEFAULT ''"),
    ("clients", "logo_path", "TEXT NOT NULL DEFAULT ''"),
    ("clients", "accent_color", "VARCHAR(9) NOT NULL DEFAULT ''"),
    ("clients", "caption_preset", "VARCHAR(30) NOT NULL DEFAULT ''"),
    ("clients", "live_schedule", "VARCHAR(120) NOT NULL DEFAULT ''"),
    ("clients", "teaser_enabled", "BOOLEAN NOT NULL DEFAULT 1"),
    ("clients", "teaser_text", "VARCHAR(160) NOT NULL DEFAULT ''"),
    ("clients", "word_fixes", "TEXT NOT NULL DEFAULT ''"),
    ("projects", "orders_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("clips", "captions_stale", "BOOLEAN NOT NULL DEFAULT 0"),
]

_INDEXES: list[str] = [
    "CREATE INDEX IF NOT EXISTS ix_clips_score ON clips (score)",
    "CREATE INDEX IF NOT EXISTS ix_clips_product_id ON clips (product_id)",
    "CREATE INDEX IF NOT EXISTS ix_products_project_id ON products (project_id)",
]


def _apply_migrations() -> None:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.begin() as connection:
        for table, column, definition in _ADDED_COLUMNS:
            if table not in tables:
                continue
            existing = {col["name"] for col in inspector.get_columns(table)}
            if column in existing:
                continue
            connection.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {definition}'))
        for statement in _INDEXES:
            connection.execute(text(statement))


def init_db() -> None:
    """Create local folders and tables if they do not exist yet."""
    config.create_directories()
    from app import models  # noqa: F401  (register tables)

    Base.metadata.create_all(bind=engine)
    _apply_migrations()


def get_db():
    """FastAPI dependency that yields one request-scoped session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
