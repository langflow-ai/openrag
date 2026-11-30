"""End-to-end OPENRAG_ENCRYPTION_KEY rotation through the backend's own readers and writers.

A single-key deployment adds the previous key as OPENRAG_ENCRYPTION_KEY2,
lets the background job re-encrypt everything, passes the status gate, and
then runs on the new key alone. Needs no running services: SQLite and the
data/config directories live under tmp_path.
"""

import base64
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import select

from config.config_manager import ConfigManager
from connectors.connection_manager import ConnectionManager
from db.migrations_runtime import run_alembic_upgrade
from db.models.user import User
from db.models.user_preferences import UserPreferences
from db.models.workspace_config import WorkspaceConfig
from utils import encryption, key_rotation

OLD_KEY = base64.b64encode(b"old-key-old-key-old-key-old-key!").decode()
NEW_KEY = base64.b64encode(b"new-key-new-key-new-key-new-key!").decode()
ROOT = Path(__file__).resolve().parents[3]

# SQLite and files only; the session app onboarding (Langflow, OpenSearch) is not needed.
pytestmark = pytest.mark.openrag_skip_app_onboard


def use_keys(monkeypatch, primary, secondary=None):
    monkeypatch.setattr(encryption, "_cached_master_secret", None)
    monkeypatch.setattr(encryption, "_cached_secondary_secret", None)
    monkeypatch.setenv("OPENRAG_ENCRYPTION_KEY", primary)
    if secondary is None:
        monkeypatch.delenv("OPENRAG_ENCRYPTION_KEY2", raising=False)
    else:
        monkeypatch.setenv("OPENRAG_ENCRYPTION_KEY2", secondary)


class Deployment:
    """One tenant's persisted state, read and written only through backend code."""

    def __init__(self, tmp_path: Path):
        self.data = tmp_path / "data"
        self.config = tmp_path / "config"
        self.data.mkdir()
        self.config.mkdir()
        self.url = f"sqlite+aiosqlite:///{self.data / 'openrag.db'}"
        self.token = self.data / "google_drive_token_alice.json"

    def env(self) -> dict[str, str]:
        return {
            "DATABASE_URL": self.url,
            "OPENRAG_DATA_PATH": str(self.data),
            "OPENRAG_CONFIG_PATH": str(self.config),
            "OPENRAG_TENANT_ID": "tenant",
        }

    async def _session(self):
        engine = create_async_engine(self.url)
        return engine, async_sessionmaker(engine, expire_on_commit=False)

    async def seed(self):
        engine, session_factory = await self._session()
        try:
            async with session_factory() as session:
                session.add(
                    User(
                        id="alice",
                        oauth_provider="google",
                        oauth_subject="sub",
                        email="alice@example.test",
                        display_name="Alice",
                    )
                )
                await session.flush()
                session.add(
                    UserPreferences(
                        user_id="alice",
                        agent_system_prompt_override="be brief",
                        provider_overrides='{"openai":{"api_key":"sk-personal"}}',
                    )
                )
                session.add(
                    WorkspaceConfig(
                        section="providers",
                        value={"openai": {"api_key": encryption.encrypt_secret("sk-workspace")}},
                    )
                )
                await session.commit()
        finally:
            await engine.dispose()

        connections = ConnectionManager(str(self.data / "connections.json"))
        await connections.create_connection(
            connector_type="aws_s3",
            name="S3",
            config={"secret_key": "aws-secret", "access_key": "aws-access", "bucket_names": ["b"]},
            user_id="alice",
        )
        config_manager = ConfigManager(str(self.config / "config.yaml"))
        config = config_manager.get_config()
        config.providers.anthropic.api_key = "sk-config"
        config_manager.save_config_file(config)
        await encryption.write_encrypted_file(str(self.token), '{"refresh_token": "rt"}')

    async def read_everything(self) -> dict[str, str]:
        """What the backend sees through its normal read paths."""
        engine, session_factory = await self._session()
        try:
            async with session_factory() as session:
                user = (await session.execute(select(User))).scalar_one()
                prefs = (await session.execute(select(UserPreferences))).scalar_one()
                workspace = (await session.execute(select(WorkspaceConfig))).scalar_one()
        finally:
            await engine.dispose()
        connections = ConnectionManager(str(self.data / "connections.json"))
        await connections.load_connections()
        (s3,) = connections.connections.values()
        config = ConfigManager(str(self.config / "config.yaml")).get_config()
        token, _ = await encryption.read_encrypted_file(str(self.token))
        return {
            "email": user.email,
            "display_name": user.display_name,
            "prompt": prefs.agent_system_prompt_override,
            "overrides": prefs.provider_overrides,
            "workspace": encryption.decrypt_secret(workspace.value["openai"]["api_key"]),
            "s3": s3.config["secret_key"],
            "config": config.providers.anthropic.api_key,
            "token": token,
        }

    async def rotate(self):
        engine = create_async_engine(self.url)
        try:
            return await key_rotation.rotate_until_converged(engine, pause=0)
        finally:
            await engine.dispose()

    def status(self, primary, secondary=None):
        env = {**os.environ, **self.env(), "OPENRAG_ENCRYPTION_KEY": primary}
        env["PYTHONPATH"] = str(ROOT / "src")
        env.pop("OPENRAG_ENCRYPTION_KEY2", None)
        if secondary:
            env["OPENRAG_ENCRYPTION_KEY2"] = secondary
        return subprocess.run(
            [sys.executable, "-m", "utils.key_rotation", "status", "--require-primary"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )


EXPECTED = {
    "email": "alice@example.test",
    "display_name": "Alice",
    "prompt": "be brief",
    "overrides": '{"openai":{"api_key":"sk-personal"}}',
    "workspace": "sk-workspace",
    "s3": "aws-secret",
    "config": "sk-config",
    "token": '{"refresh_token": "rt"}',
}


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    deployment = Deployment(tmp_path)
    for name, value in deployment.env().items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    run_alembic_upgrade()
    return deployment


@pytest.mark.asyncio
async def test_single_key_deployment_rotates_online_to_a_new_key(deployment, monkeypatch):
    # Production today: one key.
    use_keys(monkeypatch, OLD_KEY)
    await deployment.seed()
    assert await deployment.read_everything() == EXPECTED
    assert deployment.status(OLD_KEY).returncode == 0

    # Phase 1: new key encrypts, old key only decrypts. Nothing is migrated yet,
    # and every read still works.
    use_keys(monkeypatch, NEW_KEY, OLD_KEY)
    assert await deployment.read_everything() == EXPECTED
    gate = deployment.status(NEW_KEY, OLD_KEY)
    assert gate.returncode == 1, gate.stderr

    # Phase 2: the background job converges and the gate opens.
    report = await deployment.rotate()
    assert report.safe_to_remove_secondary
    gate = deployment.status(NEW_KEY, OLD_KEY)
    assert gate.returncode == 0, gate.stderr

    # Phase 3: KEY2 removed. The old key can no longer read anything, so it is
    # genuinely retired, and the backend reads everything with the new key.
    use_keys(monkeypatch, NEW_KEY)
    assert await deployment.read_everything() == EXPECTED
    use_keys(monkeypatch, OLD_KEY)
    assert deployment.status(OLD_KEY).returncode == 1


@pytest.mark.asyncio
async def test_two_step_rollout_keeps_both_pod_configs_readable(deployment, monkeypatch):
    use_keys(monkeypatch, OLD_KEY)
    await deployment.seed()

    # Step 1a: pods learn the new key as decrypt-only first.
    use_keys(monkeypatch, OLD_KEY, NEW_KEY)
    assert await deployment.read_everything() == EXPECTED
    # Step 1b: a pod promoted to the new key writes with it ...
    use_keys(monkeypatch, NEW_KEY, OLD_KEY)
    await encryption.write_encrypted_file(str(deployment.token), '{"refresh_token": "rt"}')
    # ... and a pod still on step 1a reads that write.
    use_keys(monkeypatch, OLD_KEY, NEW_KEY)
    assert await deployment.read_everything() == EXPECTED


@pytest.mark.asyncio
async def test_rollback_by_swapping_keys_converges_back(deployment, monkeypatch):
    use_keys(monkeypatch, OLD_KEY)
    await deployment.seed()
    use_keys(monkeypatch, NEW_KEY, OLD_KEY)
    await deployment.rotate()

    # Roll back mid-window: old key primary again, new key decrypt-only.
    use_keys(monkeypatch, OLD_KEY, NEW_KEY)
    assert (await deployment.rotate()).safe_to_remove_secondary
    use_keys(monkeypatch, OLD_KEY)
    assert await deployment.read_everything() == EXPECTED
