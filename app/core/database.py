"""The database engine and sessions: one SQLModel engine for the app (PostgreSQL in production,
with a pre-pinged pool of 20 + 15; SQLite in the tests), `init_db` and the request-scoped
`get_session` the web and admin routers use. API-path auth opens its own short-lived session
instead (CLAUDE.md, DB connections and request lifetime)."""

from __future__ import annotations

from collections.abc import Generator

from sqlmodel import Session, SQLModel, create_engine

from app.core.config import DATABASE_URL

_engine_kwargs: dict = {"echo": False}
if DATABASE_URL.startswith("postgresql"):
    _engine_kwargs.update(pool_pre_ping=True, pool_size=20, max_overflow=15, pool_timeout=30)
engine = create_engine(DATABASE_URL, **_engine_kwargs)


def init_db() -> None:
    SQLModel.metadata.create_all(engine)


def get_session() -> Generator[Session, None, None]:
    with Session(engine) as session:
        yield session
