import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

import db.models  # noqa: F401  — populates SQLModel metadata
from services import membership_ledger


@pytest_asyncio.fixture
async def membership_db(monkeypatch):
    """The membership ledger on a throwaway in-memory database."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(membership_ledger, "_session_factory", lambda: factory)
    yield factory
    await engine.dispose()
