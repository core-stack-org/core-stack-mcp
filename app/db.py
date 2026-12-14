"""Async SQLAlchemy engine shared by the access log."""

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.models import Base

_API_KEY_TABLES = ("access_logs", "user_queries", "clients")

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def init_engine(database_url: str) -> async_sessionmaker[AsyncSession]:
    global _engine, _session_factory
    _engine = create_async_engine(database_url, pool_pre_ping=True)
    _session_factory = async_sessionmaker(_engine, expire_on_commit=False)
    return _session_factory


def session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        raise RuntimeError("Database is not initialized")
    return _session_factory


def _ensure_api_key_columns(connection) -> None:
    """Add api_key to databases created before that column existed."""
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    for table in _API_KEY_TABLES:
        if table not in tables:
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "api_key" not in columns:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN api_key VARCHAR(512)"))
        connection.execute(
            text(f"CREATE INDEX IF NOT EXISTS ix_{table}_api_key ON {table} (api_key)")
        )


async def create_tables() -> None:
    if _engine is None:
        raise RuntimeError("Database is not initialized")
    async with _engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.run_sync(_ensure_api_key_columns)


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
