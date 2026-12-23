"""Tests for the generic /v1 connector routes through the SDK."""

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("SKIP_SDK_INTEGRATION_TESTS") == "true",
    reason="SDK integration tests skipped",
)


async def _oauth_connector_type(client) -> str:
    result = await client.connectors.list()
    for connector in result.connectors:
        if connector.kind == "oauth":
            return connector.type
    pytest.skip("No OAuth connector type is available on this instance")


class TestConnectors:
    @pytest.mark.asyncio
    async def test_list_reports_capabilities_without_connection_config(self, client):
        result = await client.connectors.list()

        assert result.connectors
        for connector in result.connectors:
            assert set(connector.capabilities.sync_scopes) <= {
                "indexed",
                "files",
                "buckets",
                "all",
            }
            if connector.capabilities.sync_scopes:
                assert connector.capabilities.sync_modes == ["full"]
            assert (connector.config_fields is not None) == (connector.capabilities.connection_api)

        # The raw body: the SDK model drops fields it does not declare.
        response = await client._request("GET", "/api/v1/connectors")
        for connector in response.json()["connectors"]:
            for connection in connector["connections"]:
                assert "config" not in connection

    @pytest.mark.asyncio
    async def test_sync_unknown_type_raises_not_found(self, client):
        from openrag_sdk.exceptions import NotFoundError

        with pytest.raises(NotFoundError):
            await client.connectors.sync("no_such_connector_type")

    @pytest.mark.asyncio
    async def test_sync_rejects_fields_that_do_not_exist_yet(self, client):
        from openrag_sdk.exceptions import ValidationError

        connector_type = await _oauth_connector_type(client)
        with pytest.raises(ValidationError):
            await client._request(
                "POST",
                f"/api/v1/connectors/{connector_type}/sync",
                json={"mode": "delta"},
            )

    @pytest.mark.asyncio
    async def test_sync_rejects_a_scope_the_type_does_not_support(self, client):
        from openrag_sdk.exceptions import ValidationError

        connector_type = await _oauth_connector_type(client)
        with pytest.raises(ValidationError, match="buckets"):
            await client.connectors.sync(connector_type, bucket_filter=["b"])

    @pytest.mark.asyncio
    async def test_oauth_connections_are_not_created_through_the_api(self, client):
        from openrag_sdk.exceptions import NotFoundError

        connector_type = await _oauth_connector_type(client)
        with pytest.raises(NotFoundError):
            await client.connectors.create_connection(connector_type, config={})
