"""SQLite engine / session setup (local file only)."""

from __future__ import annotations

from sqlalchemy import create_engine, event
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


def init_db() -> None:
    """Create local folders and tables if they do not exist yet."""
    config.create_directories()
    from app import models  # noqa: F401  (register tables)

    Base.metadata.create_all(bind=engine)


def get_db():
    """FastAPI dependency that yields one request-scoped session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
