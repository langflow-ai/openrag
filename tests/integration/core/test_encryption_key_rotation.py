"""End-to-end OPENRAG_ENCRYPTION_KEY rotation.

Two levels:

- In-process: a single-key deployment adds the previous key as
  OPENRAG_ENCRYPTION_KEY2, lets the rotation job re-encrypt everything, passes the
  status gate, and then runs on the new key alone.
- Real backend: the same lifecycle with the actual backend process
  (``python src/main.py``) restarted per phase with each key configuration, the
  way an operator rotates a running product.

SQLite and the data/config/key directories live under tmp_path. The real-backend
tests run with Langflow disabled; OpenSearch only needs to be reachable as in the
rest of this suite.
"""

import base64
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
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
NEWER_KEY = base64.b64encode(b"newer-key-newer-key-newer-key-!!").decode()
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
                        # connector_oauth: a section the running backend never rewrites.
                        section="connector_oauth",
                        value={
                            "google_drive": {
                                "client_id": "gd-client",
                                "client_secret": encryption.encrypt_secret("sk-workspace"),
                            }
                        },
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
                # The running backend adds rows of its own; read the seeded ones.
                user = (await session.execute(select(User).where(User.id == "alice"))).scalar_one()
                prefs = (
                    await session.execute(
                        select(UserPreferences).where(UserPreferences.user_id == "alice")
                    )
                ).scalar_one()
                workspace = (
                    await session.execute(
                        select(WorkspaceConfig).where(WorkspaceConfig.section == "connector_oauth")
                    )
                ).scalar_one()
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
            "workspace": encryption.decrypt_secret(
                workspace.value["google_drive"]["client_secret"]
            ),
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


# --------------------------------------------------------------------------
# Real backend process
# --------------------------------------------------------------------------

STARTUP_TIMEOUT_S = 120
ROTATION_TIMEOUT_S = 120


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Backend:
    """The real backend process, restarted per phase like an operator would."""

    def __init__(self, deployment: Deployment, tmp_path: Path):
        self.deployment = deployment
        self.tmp_path = tmp_path
        self.keys_dir = tmp_path / "jwt-keys"
        self.keys_dir.mkdir()
        self.process: subprocess.Popen | None = None
        self.log_path: Path | None = None
        self.port = 0
        self.runs = 0

    def _env(self, primary: str | None, secondary: str | None) -> dict[str, str]:
        env = {**os.environ, **self.deployment.env()}
        env.update(
            {
                # Empty means unset to the backend, and it stops a developer's
                # .env (loaded with override=False) from filling the slot.
                "OPENRAG_ENCRYPTION_KEY": primary or "",
                "OPENRAG_ENCRYPTION_KEY2": secondary or "",
                "OPENRAG_KEYS_PATH": str(self.keys_dir),
                "OPENRAG_BACKEND_PORT": str(self.port),
                "OPENRAG_BACKEND_ROUTER_ENABLE": "false",
                "OPENRAG_BOOTSTRAP_OS_SECURITY_ON_STARTUP": "false",
                "OPENRAG_ENSURE_INDEX_REPLICAS_ON_STARTUP": "false",
                "DISABLE_LANGFLOW": "true",
                "DISABLE_STARTUP_INGEST": "true",
                "OPENRAG_ENFORCE_PREREQUISITES": "false",
                # No-auth mode skips loading stored connections; any OAuth client
                # config makes the backend load (and so decrypt) them at startup.
                "GOOGLE_OAUTH_CLIENT_ID": "e2e-client",
                "GOOGLE_OAUTH_CLIENT_SECRET": "e2e-secret",
                # The assertions read the human-readable INFO log lines.
                "LOG_FORMAT": "console",
                "LOG_LEVEL": "INFO",
            }
        )
        env.pop("PYTHONPATH", None)
        return env

    def launch(self, primary: str | None, secondary: str | None = None) -> None:
        assert self.process is None, "stop the previous backend first"
        self.runs += 1
        self.port = _free_port()
        self.log_path = self.tmp_path / f"backend-{self.runs}.log"
        log = self.log_path.open("w")
        self.process = subprocess.Popen(
            [sys.executable, "src/main.py"],
            cwd=ROOT,
            env=self._env(primary, secondary),
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        log.close()

    def start(self, primary: str | None, secondary: str | None = None) -> None:
        """Start the backend and wait until /health answers."""
        self.launch(primary, secondary)
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while time.monotonic() < deadline:
            assert self.process is not None
            if self.process.poll() is not None:
                pytest.fail(f"backend exited during startup:\n{self.tail()}")
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/health", timeout=2
                ) as response:
                    if response.status == 200:
                        return
            except OSError:
                pass
            time.sleep(0.5)
        pytest.fail(f"backend not healthy after {STARTUP_TIMEOUT_S}s:\n{self.tail()}")

    def wait_for_exit(self, timeout: float = STARTUP_TIMEOUT_S) -> int:
        assert self.process is not None
        code = self.process.wait(timeout=timeout)
        self.process = None
        return code

    def wait_for_log(self, text: str, timeout: float = ROTATION_TIMEOUT_S) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if text in self.log():
                return
            time.sleep(0.5)
        pytest.fail(f"backend never logged {text!r}:\n{self.tail()}")

    def stop(self) -> str:
        """Stop the backend; return its complete log."""
        if self.process is not None:
            os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()
            self.process = None
        return self.log()

    def log(self) -> str:
        return self.log_path.read_text(errors="replace") if self.log_path else ""

    def tail(self, lines: int = 60) -> str:
        return "\n".join(self.log().splitlines()[-lines:])


def assert_serving_without_decrypt_errors(log: str) -> None:
    assert "Failed to decrypt" not in log
    # The seeded connection loaded, so the backend decrypted its credentials;
    # a record it can't decrypt is skipped and logged instead.
    assert "Loaded persisted connector connections" in log
    assert "loaded_count: 1" in log
    assert "Skipping stored connection" not in log


def stored_kids(deployment: Deployment) -> set[str]:
    """kid of every envelope in the files the backend wrote."""
    kids: set[str] = set()

    def collect(value):
        if isinstance(value, dict):
            if value.get("algorithm") == "AES-256-GCM":
                kids.add(value.get("kid", "<none>"))
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    for name in ("connections.json", deployment.token.name):
        collect(json.loads((deployment.data / name).read_text()))
    return kids


def write_pre_kid_token(deployment: Deployment, key: str) -> Path:
    """A token cache written by a release older than two-key support: raw-key format, no kid."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = b"\x07" * 12
    ciphertext = AESGCM(base64.b64decode(key)).encrypt(
        nonce, b'{"refresh_token": "legacy"}', b"tenant_id:tenant"
    )
    path = deployment.data / "sharepoint_token.json"
    path.write_text(
        json.dumps(
            {
                "algorithm": "AES-256-GCM",
                "tenant_id": "tenant",
                "nonce": base64.b64encode(nonce).decode(),
                "ciphertext": base64.b64encode(ciphertext).decode(),
            }
        )
    )
    return path


async def read_pre_kid_token(path: Path) -> str | None:
    return (await encryption.read_encrypted_file(str(path)))[0]


@pytest.fixture
def backend(deployment, tmp_path):
    backend = Backend(deployment, tmp_path)
    yield backend
    backend.stop()


@pytest.mark.asyncio
async def test_backend_on_a_single_key_keeps_working_after_the_upgrade(
    deployment, backend, monkeypatch
):
    """A product that has only ever used one key upgrades without config changes."""
    use_keys(monkeypatch, OLD_KEY)
    await deployment.seed()
    legacy = write_pre_kid_token(deployment, OLD_KEY)

    backend.start(OLD_KEY)
    log = backend.stop()

    assert_serving_without_decrypt_errors(log)
    assert "Two-key mode" not in log
    assert "Key rotation" not in log
    assert await deployment.read_everything() == EXPECTED
    assert await read_pre_kid_token(legacy) == '{"refresh_token": "legacy"}'
    assert deployment.status(OLD_KEY).returncode == 0


@pytest.mark.asyncio
async def test_backend_rotates_a_single_key_product_to_a_new_key(deployment, backend, monkeypatch):
    """Single key in production -> add the new key with the old one as KEY2 -> new key only."""
    use_keys(monkeypatch, OLD_KEY)
    await deployment.seed()
    legacy = write_pre_kid_token(deployment, OLD_KEY)
    old_kid, new_kid = encryption.key_id(OLD_KEY), encryption.key_id(NEW_KEY)

    # Production today.
    backend.start(OLD_KEY)
    assert_serving_without_decrypt_errors(backend.stop())
    assert stored_kids(deployment) == {old_kid}

    # Phase 1-2: new key primary, old key decrypt-only. The job runs in the background.
    backend.start(NEW_KEY, OLD_KEY)
    backend.wait_for_log("Key rotation complete")
    log = backend.stop()
    assert "Two-key mode" in log
    assert "Key rotation started" in log
    assert "Key rotation stalled" not in log
    assert_serving_without_decrypt_errors(log)
    assert deployment.status(NEW_KEY, OLD_KEY).returncode == 0
    assert stored_kids(deployment) == {new_kid}
    # The pre-kid raw-key cache was upgraded too.
    assert json.loads(legacy.read_text())["kid"] == new_kid

    # Phase 3: KEY2 removed. No job, and everything reads with the new key alone.
    backend.start(NEW_KEY)
    log = backend.stop()
    assert "Key rotation" not in log
    assert_serving_without_decrypt_errors(log)
    use_keys(monkeypatch, NEW_KEY)
    assert await deployment.read_everything() == EXPECTED
    assert await read_pre_kid_token(legacy) == '{"refresh_token": "legacy"}'
    assert deployment.status(NEW_KEY).returncode == 0
    # The old key is genuinely retired.
    assert deployment.status(OLD_KEY).returncode == 1


@pytest.mark.asyncio
async def test_backend_rolls_back_a_rotation_by_swapping_keys(deployment, backend, monkeypatch):
    use_keys(monkeypatch, OLD_KEY)
    await deployment.seed()

    backend.start(NEW_KEY, OLD_KEY)
    backend.wait_for_log("Key rotation complete")
    backend.stop()

    # Something is wrong: swap the keys back. The job moves everything to the old key.
    backend.start(OLD_KEY, NEW_KEY)
    backend.wait_for_log("Key rotation complete")
    assert_serving_without_decrypt_errors(backend.stop())
    assert stored_kids(deployment) == {encryption.key_id(OLD_KEY)}

    backend.start(OLD_KEY)
    assert_serving_without_decrypt_errors(backend.stop())
    use_keys(monkeypatch, OLD_KEY)
    assert await deployment.read_everything() == EXPECTED
    assert deployment.status(OLD_KEY).returncode == 0


@pytest.mark.asyncio
async def test_backend_second_rotation_retires_the_first_key(deployment, backend, monkeypatch):
    use_keys(monkeypatch, OLD_KEY)
    await deployment.seed()

    backend.start(NEW_KEY, OLD_KEY)
    backend.wait_for_log("Key rotation complete")
    backend.stop()
    backend.start(NEW_KEY)
    backend.stop()

    # Next scheduled rotation: the current key becomes KEY2.
    backend.start(NEWER_KEY, NEW_KEY)
    backend.wait_for_log("Key rotation complete")
    backend.stop()
    backend.start(NEWER_KEY)
    assert_serving_without_decrypt_errors(backend.stop())

    assert stored_kids(deployment) == {encryption.key_id(NEWER_KEY)}
    use_keys(monkeypatch, NEWER_KEY)
    assert await deployment.read_everything() == EXPECTED
    assert deployment.status(NEW_KEY).returncode == 1
    assert deployment.status(OLD_KEY).returncode == 1


@pytest.mark.asyncio
async def test_backend_rejects_or_ignores_misconfigured_keys(deployment, backend, monkeypatch):
    use_keys(monkeypatch, OLD_KEY)
    await deployment.seed()

    # The previous key alone can't encrypt: the backend refuses to start.
    backend.launch(None, OLD_KEY)
    assert backend.wait_for_exit() != 0
    assert "OPENRAG_ENCRYPTION_KEY2 is set but OPENRAG_ENCRYPTION_KEY is not" in backend.log()

    # The same key in both slots: warned about, ignored, no job.
    backend.start(OLD_KEY, OLD_KEY)
    log = backend.stop()
    assert "OPENRAG_ENCRYPTION_KEY2 equals OPENRAG_ENCRYPTION_KEY and is ignored" in log
    assert "Key rotation" not in log
    assert_serving_without_decrypt_errors(log)
