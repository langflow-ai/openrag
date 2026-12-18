"""A sign-in that started before a config change must not republish the old connector."""

import asyncio

import pytest

from connectors.connection_manager import ConnectionConfig, ConnectionManager


class _SlowConnector:
    def __init__(self, started: asyncio.Event, release: asyncio.Event):
        self.started = started
        self.release = release
        self.is_authenticated = True

    async def authenticate(self) -> bool:
        self.started.set()
        await self.release.wait()
        return True


@pytest.mark.asyncio
async def test_sign_in_does_not_cache_a_connector_after_the_config_changes(tmp_path, monkeypatch):
    manager = ConnectionManager(connections_file=str(tmp_path / "connections.json"))
    manager.connections["c1"] = ConnectionConfig(
        connection_id="c1",
        connector_type="installed_demo",
        name="demo",
        config={"password": "old"},
        user_id="alice",
    )
    started = asyncio.Event()
    release = asyncio.Event()
    manager._create_connector = lambda config: _SlowConnector(started, release)
    monkeypatch.setattr(manager, "save_connections", _async_noop)

    signing_in = asyncio.create_task(manager.get_connector("c1"))
    await started.wait()
    await manager.update_connection("c1", config={"password": "new"})
    release.set()

    assert await signing_in is None
    assert "c1" not in manager.active_connectors


async def _async_noop():
    return None
