import asyncio
import concurrent.futures
import os
import ssl
import threading
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import agentd.patch as agentd_patch
import httpx
from dotenv import load_dotenv
from openai import AsyncOpenAI
from opensearchpy import AsyncOpenSearch
from opensearchpy._async.http_aiohttp import AIOHttpConnection

from config.embedding_constants import OPENAI_DEFAULT_EMBEDDING_MODEL
from config.paths import get_flows_path
from utils.container_utils import determine_docling_host, get_container_host
from utils.embedding_fields import build_knn_vector_field
from utils.env_utils import get_env_float, get_env_int, get_env_set
from utils.logging_config import get_logger
from utils.openai_compat import install_agentd_response_event_compat
from utils.upload_limits import max_upload_mb_from_env

# Import configuration manager
from .config_manager import config_manager

DISABLE_LANGFLOW_ENV_VALUE = os.environ.get("DISABLE_LANGFLOW")
load_dotenv(override=False)
load_dotenv("../", override=False)

logger = get_logger(__name__)

# agentd builds Responses stream events with a model shape older than the
# installed OpenAI SDK expects. Patch before the first patched client is built,
# otherwise langflowless streaming chat dies on the first tool call.
install_agentd_response_event_compat(agentd_patch)
patch_openai_with_mcp = agentd_patch.patch_openai_with_mcp


def get_legacy_embedding_provider_map_json() -> str | None:
    """Return the operator-supplied legacy embedding provider mapping JSON."""
    return os.getenv("OPENRAG_LEGACY_EMBEDDING_PROVIDER_MAP")


def get_rhoai_env_credentials() -> dict[str, str | None]:
    """Return the raw ``RHOAI_*`` first-boot seed values, keyed by credential field.

    Seeds the ``rhoai`` provider enhancement (see
    ``enhancements/providers/redhat/openshift_ai.py``). Values are passed through
    unvalidated: the enhancement owns parsing, and an invalid
    ``embedding_max_concurrency`` falls back to its default with a warning.
    """
    return {
        "api_base": os.getenv("RHOAI_ENDPOINT"),
        "embedding_api_base": os.getenv("RHOAI_EMBEDDINGS_ENDPOINT"),
        "api_key": os.getenv("RHOAI_API_KEY"),
        "ssl_verify": os.getenv("RHOAI_TLS_VERIFY"),
        "embedding_max_concurrency": os.getenv("RHOAI_EMBEDDING_MAX_CONCURRENCY"),
    }


def get_opensearch_index_name_override() -> str | None:
    """Return the raw ``OPENSEARCH_INDEX_NAME`` env override.

    This is a role-gated infra setting, not a user preference; it is resolved
    into the ``knowledge`` config by ``apply_index_name_env_override``.
    """
    return os.getenv("OPENSEARCH_INDEX_NAME")


# Environment variables
OPENSEARCH_HOST = os.getenv("OPENSEARCH_HOST", "localhost")
OPENSEARCH_PORT = get_env_int("OPENSEARCH_PORT", 9200)
OPENSEARCH_URL = f"https://{OPENSEARCH_HOST}:{OPENSEARCH_PORT}"
_os_pool_maxsize = get_env_int("OPENSEARCH_POOL_MAXSIZE")
OPENSEARCH_POOL_MAXSIZE: int = max(10 if _os_pool_maxsize is None else _os_pool_maxsize, 1)

# Path to a PEM CA bundle for verifying the OpenSearch TLS certificate.
# Set via OPENSEARCH_CA_CERTS env var (file path, not the cert content itself).
# The operator mounts the opensearch-ca secret and sets this path automatically
# when OpenSearchSpec.caSecret is configured.
OPENSEARCH_CA_CERTS = os.getenv("OPENSEARCH_CA_CERTS")  # e.g. /app/certs/opensearch-ca/ca.crt
_openrag_os_verify_env = os.getenv("OPENSEARCH_VERIFY_CERTS")
if _openrag_os_verify_env is None:
    # A configured CA bundle is a clear signal verification should be on;
    # opensearch-py otherwise ignores ca_certs entirely when verify_certs=False.
    OPENSEARCH_VERIFY_CERTS = bool(OPENSEARCH_CA_CERTS)
else:
    OPENSEARCH_VERIFY_CERTS = _openrag_os_verify_env.lower() in ("true", "1", "yes")

# Hostname validation is independent from CA validation. Keep it disabled by
# default for existing deployments whose OpenSearch endpoint name differs from
# the certificate's SAN; operators can enable it explicitly when they match.
OPENSEARCH_SSL_ASSERT_HOSTNAME = os.getenv(
    "OPENSEARCH_SSL_ASSERT_HOSTNAME", "false"
).strip().lower() in (
    "true",
    "1",
    "yes",
)

# Validate TLS configuration at import time so misconfigurations surface on startup.
if OPENSEARCH_CA_CERTS and not os.path.isfile(OPENSEARCH_CA_CERTS):
    raise RuntimeError(f"OPENSEARCH_CA_CERTS path does not exist: {OPENSEARCH_CA_CERTS!r}")
if OPENSEARCH_VERIFY_CERTS and not OPENSEARCH_CA_CERTS:
    logger.warning(
        "OPENSEARCH_VERIFY_CERTS=true but OPENSEARCH_CA_CERTS is not set; "
        "TLS verification will use the system CA bundle, which will likely "
        "reject a self-signed OpenSearch certificate."
    )

# --- Backend TLS (serve HTTPS) --------------------------------------------
# When both are set, uvicorn is started with SSL enabled.  If absent the
# backend continues to serve plain HTTP (no regression for existing deploys).
OPENRAG_TLS_CERT_PATH = os.getenv("OPENRAG_TLS_CERT_PATH")  # e.g. /app/certs/tls.crt
OPENRAG_TLS_KEY_PATH = os.getenv("OPENRAG_TLS_KEY_PATH")  # e.g. /app/certs/tls.key

if bool(OPENRAG_TLS_CERT_PATH) != bool(OPENRAG_TLS_KEY_PATH):
    raise RuntimeError(
        "OPENRAG_TLS_CERT_PATH and OPENRAG_TLS_KEY_PATH must be set together or not at all."
    )
for _tls_path, _tls_var in (
    (OPENRAG_TLS_CERT_PATH, "OPENRAG_TLS_CERT_PATH"),
    (OPENRAG_TLS_KEY_PATH, "OPENRAG_TLS_KEY_PATH"),
):
    if _tls_path and not os.path.isfile(_tls_path):
        raise RuntimeError(f"{_tls_var} path does not exist: {_tls_path!r}")

# Optional: Langflow-specific OpenSearch endpoint
LANGFLOW_OPENSEARCH_HOST = os.getenv("LANGFLOW_OPENSEARCH_HOST")
LANGFLOW_OPENSEARCH_PORT = get_env_int("LANGFLOW_OPENSEARCH_PORT")


def get_langflow_opensearch_url() -> str:
    """OpenSearch URL for Langflow to use.

    Uses LANGFLOW_OPENSEARCH_HOST (and LANGFLOW_OPENSEARCH_PORT or OPENSEARCH_PORT)
    when configured, otherwise falls back to OPENSEARCH_URL env var or container default.
    """
    if LANGFLOW_OPENSEARCH_HOST:
        port = LANGFLOW_OPENSEARCH_PORT or OPENSEARCH_PORT
        return f"https://{LANGFLOW_OPENSEARCH_HOST}:{port}"
    return os.getenv(
        "OPENSEARCH_URL",
        f"https://{os.getenv('OPENSEARCH_HOST', 'opensearch')}:"
        f"{os.getenv('OPENSEARCH_INTERNAL_PORT', '9200')}",
    )


OPENSEARCH_USERNAME = os.getenv("OPENSEARCH_USERNAME", "admin")
OPENSEARCH_PASSWORD = os.getenv("OPENSEARCH_PASSWORD")

# Gate the OpenSearch node-count readiness check ("OS node_count" flag).
# Enabled by default; set to false on small/single-node clusters.
OPENSEARCH_NODE_COUNT_CHECK_ENABLED = os.getenv(
    "OPENSEARCH_NODE_COUNT_CHECK_ENABLED", "true"
).strip().lower() in ("true", "1", "yes")

# Expected cluster size, used only when the node-count check is enabled.
OPENSEARCH_EXPECTED_DATA_NODE_COUNT = get_env_int("OPENSEARCH_EXPECTED_DATA_NODE_COUNT", 3)
# Minimum reachable cluster-manager (master) nodes, gated by the same flag.
OPENSEARCH_EXPECTED_CLUSTER_MANAGER_COUNT = get_env_int(
    "OPENSEARCH_EXPECTED_CLUSTER_MANAGER_COUNT", 3
)
# Minimum reachable coordinating-only nodes, gated by the same flag.
OPENSEARCH_EXPECTED_COORDINATING_NODE_COUNT = get_env_int(
    "OPENSEARCH_EXPECTED_COORDINATING_NODE_COUNT", 3
)
# Max readiness-probe attempts for the lifespan startup bootstrap (exponential
# backoff between tries). Higher than other callers because a large cluster can
# take longer to fully form; raise further for very large clusters.
OPENSEARCH_WAIT_MAX_RETRIES = get_env_int("OPENSEARCH_WAIT_MAX_RETRIES", 100)


def get_opensearch_username() -> str:
    """OpenSearch admin/basic-auth username, read per-call so runtime/test
    overrides (e.g. credentials supplied during onboarding) take effect without
    a restart. Falls back to the value captured at import time, then "admin"."""
    return os.getenv("OPENSEARCH_USERNAME") or OPENSEARCH_USERNAME or "admin"


def get_opensearch_password() -> str | None:
    """OpenSearch basic-auth password, read per-call so runtime/test overrides
    take effect without a restart. Falls back to the import-time value."""
    return os.getenv("OPENSEARCH_PASSWORD") or OPENSEARCH_PASSWORD


OPENRAG_FQDN = os.getenv("OPENRAG_FQDN")
LANGFLOW_PORT = get_env_int("LANGFLOW_PORT", 7860)
LANGFLOW_URL = os.getenv("LANGFLOW_URL", f"http://localhost:{LANGFLOW_PORT}")
# TLS verification for outbound calls FROM the backend TO Langflow.
# Same pattern as OPENSEARCH_CA_CERTS / OPENSEARCH_VERIFY_CERTS.
LANGFLOW_CA_CERTS = os.getenv("LANGFLOW_CA_CERTS")  # e.g. /app/certs/langflow-ca/ca.crt
_langflow_verify_env = os.getenv("LANGFLOW_VERIFY_CERTS")
if _langflow_verify_env is None:
    # A configured CA bundle is a clear signal verification should be on;
    # an explicit env var value (including "false") always wins either way.
    LANGFLOW_VERIFY_CERTS = bool(LANGFLOW_CA_CERTS)
else:
    LANGFLOW_VERIFY_CERTS = _langflow_verify_env.lower() in ("true", "1", "yes")

if LANGFLOW_CA_CERTS and not os.path.isfile(LANGFLOW_CA_CERTS):
    raise RuntimeError(f"LANGFLOW_CA_CERTS path does not exist: {LANGFLOW_CA_CERTS!r}")
if LANGFLOW_VERIFY_CERTS and not LANGFLOW_CA_CERTS:
    logger.warning(
        "LANGFLOW_VERIFY_CERTS=true but LANGFLOW_CA_CERTS is not set; "
        "TLS verification will use the system CA bundle."
    )


def _langflow_tls_kwargs() -> dict[str, Any]:
    """httpx TLS kwargs for outbound backend -> Langflow connections.

    Reuses the backend's own server cert/key (OPENRAG_TLS_CERT_PATH/KEY_PATH)
    as the client cert, so Langflow's mTLS mode (if enabled) can authenticate
    the backend as a caller.

    Builds the ssl.SSLContext explicitly rather than passing `verify`/`cert`
    straight to httpx: httpx's own create_ssl_context() returns early when
    `verify` is a CA-bundle path, before it ever calls load_cert_chain(), so
    the client cert would otherwise be silently dropped.
    """
    if not LANGFLOW_VERIFY_CERTS:
        # Explicit opt-out wins even if a CA bundle happens to be configured.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    elif LANGFLOW_CA_CERTS:
        ctx = ssl.create_default_context(cafile=LANGFLOW_CA_CERTS)
    else:
        ctx = ssl.create_default_context()

    if OPENRAG_TLS_CERT_PATH and OPENRAG_TLS_KEY_PATH:
        ctx.load_cert_chain(OPENRAG_TLS_CERT_PATH, OPENRAG_TLS_KEY_PATH)

    return {"verify": ctx}


def _backend_tls_kwargs() -> dict[str, Any]:
    """httpx TLS kwargs for the router calling the co-located backend over loopback/internal URL.

    When the backend has TLS enabled (OPENRAG_TLS_CERT_PATH or https scheme),
    the router uses an SSLContext that trusts LANGFLOW_CA_CERTS (or system CA)
    and disables hostname checking since loopback (127.0.0.1) won't match the
    service certificate's SAN/CN.
    """
    if not (OPENRAG_TLS_CERT_PATH or OPENRAG_BACKEND_INTERNAL_URL.startswith("https://")):
        return {}

    if not LANGFLOW_VERIFY_CERTS:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    elif LANGFLOW_CA_CERTS:
        ctx = ssl.create_default_context(cafile=LANGFLOW_CA_CERTS)
        ctx.check_hostname = False
    else:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False

    return {"verify": ctx}


# Optional: public URL for browser links (e.g., http://localhost:7860)
LANGFLOW_PUBLIC_URL = os.getenv("LANGFLOW_PUBLIC_URL")
LANGFLOW_CHAT_FLOW_ID = os.getenv("LANGFLOW_CHAT_FLOW_ID") or "1098eea1-6649-4e1d-aed1-b77249fb8dd0"


DISABLE_LANGFLOW = (DISABLE_LANGFLOW_ENV_VALUE or "false").strip().lower() in (
    "true",
    "1",
    "yes",
)


def get_disable_langflow_env_value() -> str | None:
    """Return the process-level master override.

    TUI .env parsing is intentionally non-mutating, so this remains the value
    supplied by the process rather than a value from a previously loaded file.
    """

    return DISABLE_LANGFLOW_ENV_VALUE


def get_process_environment() -> dict[str, str]:
    """Return a copy of the inherited process environment for TUI consumers."""

    return dict(os.environ)


DISABLE_CHAT_WITH_LANGFLOW = os.getenv("DISABLE_CHAT_WITH_LANGFLOW", "false").lower() in (
    "true",
    "1",
    "yes",
)
LANGFLOW_INGEST_FLOW_ID = (
    os.getenv("LANGFLOW_INGEST_FLOW_ID") or "5488df7c-b93f-4f87-a446-b67028bc0813"
)
LANGFLOW_URL_INGEST_FLOW_ID = (
    os.getenv("LANGFLOW_URL_INGEST_FLOW_ID") or "72c3d17c-2dac-4a73-b48a-6518473d7830"
)
DEFAULT_CHUNK_SIZE = 1000
DEFAULT_CHUNK_OVERLAP = 200
OPENRAG_BACKEND_PORT = get_env_int("OPENRAG_BACKEND_PORT", 8000)

# CORS – comma-separated list of allowed origins (e.g. "https://app.example.com,https://admin.example.com").
# Unset → defaults to http://localhost:3000.  Set to "" to disable CORS entirely.
_raw_cors_origins = os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:3000")
CORS_ALLOWED_ORIGINS: list[str] = [
    o.strip() for o in _raw_cors_origins.split(",") if o.strip() and o.strip() != "*"
]
OPENRAG_BACKEND_INTERNAL_URL = os.getenv(
    "OPENRAG_BACKEND_INTERNAL_URL",
    f"http://openrag-backend:{OPENRAG_BACKEND_PORT}",
).rstrip("/")


def get_langflow_llm_base_url() -> str:
    """OpenAI-compatible base URL Langflow should call.

    When the narrowed backend router is enabled, Langflow uses its private,
    unversioned LLM paths; the router maps them onto the backend's public /v1
    API. SaaS network policy exposes that port rather than the full backend.

    OPENRAG_LLM_PROXY_URL remains an explicit escape hatch for deployments
    with a separate proxy or Service.
    """
    override = os.getenv("OPENRAG_LLM_PROXY_URL")
    if override:
        return override.rstrip("/")
    if OPENRAG_BACKEND_ROUTER_ENABLE:
        return OPENRAG_BACKEND_ROUTER_URL
    return f"{OPENRAG_BACKEND_INTERNAL_URL}/v1"


# --- Backend ingestion-callback proxy router ------------------------------
# A standalone, minimal uvicorn app (spun up in the same process as the main
# backend, on its own port) that proxies ONLY the Langflow ingest callback
# (POST /internal/ingest/chunks) to the real backend. When enabled, Langflow is
# pointed at the router instead of the backend internal URL, so Langflow's
# reachable surface narrows to that single endpoint.
INGEST_CALLBACK_PATH = "/internal/ingest/chunks"


# Default depends on OPENRAG_RUN_MODE:
#   * saas                 -> "true" (the platform requires the narrowed surface)
#   * anything else        -> "false" (today's behaviour preserved)
# An explicit OPENRAG_BACKEND_ROUTER_ENABLE value always wins.
def _resolve_backend_router_enable_default() -> str:
    from utils.run_mode_utils import is_run_mode_saas

    return "true" if is_run_mode_saas() else "false"


OPENRAG_BACKEND_ROUTER_ENABLE = os.getenv(
    "OPENRAG_BACKEND_ROUTER_ENABLE", _resolve_backend_router_enable_default()
).lower() in (
    "true",
    "1",
    "yes",
)
OPENRAG_BACKEND_ROUTER_HOST = os.getenv("OPENRAG_BACKEND_ROUTER_HOST", "0.0.0.0")
OPENRAG_BACKEND_ROUTER_PORT = get_env_int("OPENRAG_BACKEND_ROUTER_PORT", 8100)


def _derive_router_url() -> str:
    """Default router URL: the backend host on the router port.

    The router runs in the SAME pod/container as the backend, so it shares the
    backend's host and differs only by port. Deriving from
    OPENRAG_BACKEND_INTERNAL_URL means this resolves correctly in every
    environment that var already works in (Helm, operator) with no new Service.

    Always uses http:// regardless of the parent URL's scheme: the router is a
    plain uvicorn process with no TLS configured, so pointing Langflow at
    https://host:8100 would cause an SSL WRONG_VERSION_NUMBER error when
    OPENRAG_BACKEND_INTERNAL_URL is set to https://.
    """
    parts = urlsplit(OPENRAG_BACKEND_INTERNAL_URL)
    host = parts.hostname or "openrag-backend"
    netloc = f"{host}:{OPENRAG_BACKEND_ROUTER_PORT}"
    return urlunsplit(("http", netloc, "", "", ""))


# Externally reachable base URL Langflow calls back to. Defaults to the backend
# host on the router port; override only if fronted by a separate Service/ingress.
OPENRAG_BACKEND_ROUTER_URL = (
    os.getenv("OPENRAG_BACKEND_ROUTER_URL") or _derive_router_url()
).rstrip("/")


# Upstream the router FORWARDS callbacks to. The router is co-located with the
# backend (same process), so the HOST is always loopback — but the scheme/port
# are sourced from OPENRAG_BACKEND_INTERNAL_URL so the upstream tracks the
# backend's configured port automatically. We force 127.0.0.1 (not the advertised
# service name) because that name need not resolve where the router runs (e.g. a
# host-run backend). Loopback is correct in every mode: host dev, single
# container, and same k8s pod.
#
# When the backend is TLS-enabled (OPENRAG_TLS_CERT_PATH is set or OPENRAG_BACKEND_INTERNAL_URL is https),
# uvicorn on port 8000 speaks HTTPS. The router must connect via https://.
def _derive_router_upstream_url() -> str:
    parts = urlsplit(OPENRAG_BACKEND_INTERNAL_URL)
    port = parts.port or 8000
    scheme = "https" if (OPENRAG_TLS_CERT_PATH or parts.scheme == "https") else "http"
    return urlunsplit((scheme, f"127.0.0.1:{port}", "", "", ""))


OPENRAG_BACKEND_ROUTER_UPSTREAM_URL = (
    os.getenv("OPENRAG_BACKEND_ROUTER_UPSTREAM_URL") or _derive_router_upstream_url()
).rstrip("/")


def get_ingest_callback_url() -> str:
    """URL Langflow should call back to: the router when enabled, else the backend."""
    base = (
        OPENRAG_BACKEND_ROUTER_URL
        if OPENRAG_BACKEND_ROUTER_ENABLE
        else OPENRAG_BACKEND_INTERNAL_URL
    )
    return f"{base}{INGEST_CALLBACK_PATH}"


NUDGES_FLOW_ID = os.getenv("NUDGES_FLOW_ID") or "ebc01d31-1976-46ce-a385-b0240327226c"


# Langflow superuser credentials for API key generation
LANGFLOW_AUTO_LOGIN = os.getenv("LANGFLOW_AUTO_LOGIN", "False").lower() in ("true", "1", "yes")
LANGFLOW_SUPERUSER = os.getenv("LANGFLOW_SUPERUSER")
LANGFLOW_SUPERUSER_PASSWORD = os.getenv("LANGFLOW_SUPERUSER_PASSWORD")
# Allow explicit key via environment; generation will be skipped if set
LANGFLOW_KEY = os.getenv("LANGFLOW_KEY")
SESSION_SECRET = os.getenv("SESSION_SECRET") or "your-secret-key-change-in-production"
# Optional explicit JWT signing key. When set (and IBM auth is off),
# RSA keypair generation is skipped. Read here so callers don't poke
# os.environ directly.
JWT_SIGNING_KEY = os.getenv("JWT_SIGNING_KEY")
GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID")
MICROSOFT_GRAPH_OAUTH_CLIENT_ID = os.getenv("MICROSOFT_GRAPH_OAUTH_CLIENT_ID")
MICROSOFT_GRAPH_OAUTH_CLIENT_SECRET = os.getenv("MICROSOFT_GRAPH_OAUTH_CLIENT_SECRET")
GOOGLE_OAUTH_CLIENT_SECRET = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET")
# Optional comma-separated list of Azure AD tenant UUIDs. When set, tokens from
# tenants not in this list are rejected (business policy, not a standards requirement).
# When unset, any tenant whose token passes signature/audience/expiry checks is accepted.
MICROSOFT_ALLOWED_TENANT_IDS: set[str] | None = get_env_set("MICROSOFT_ALLOWED_TENANT_IDS")

# IBM AMS authentication (Watsonx Data embedded mode)
IBM_AUTH_ENABLED = os.getenv("IBM_AUTH_ENABLED", "false").lower() in ("true", "1", "yes")
OPENRAG_TENANT_ID = os.getenv("OPENRAG_TENANT_ID", "openrag")
IBM_JWT_PUBLIC_KEY_URL = os.getenv("IBM_JWT_PUBLIC_KEY_URL", "")
IBM_SESSION_COOKIE_NAME = os.getenv("IBM_SESSION_COOKIE_NAME", "ibm-openrag-session")
IBM_CREDENTIALS_HEADER = os.getenv("IBM_CREDENTIALS_HEADER", "X-IBM-LH-Credentials")


# ── JWT roles claim ─────────────────────────────────────────────
# These are exposed as functions (not module constants) so they are read
# per-call: auth/jwt_roles.py must pick up runtime overrides, and the unit
# tests drive them via monkeypatch.setenv. This mirrors is_rbac_enforced(),
# which reads OPENRAG_RBAC_ENFORCE the same way.


def get_jwt_roles_claim() -> str:
    """Name of the JWT claim that carries the user's OpenRAG roles.

    The claim's value MUST be a JSON array of strings; anything else is
    treated as no roles and rejected (HTTP 401) when JWT-role sync is active.
    """
    return os.getenv("OPENRAG_JWT_ROLES_CLAIM", "openrag_roles")


# Mapping from OpenRAG built-in role -> JWT claim value. When the JWT roles
# claim contains the returned value, the user is granted that OpenRAG role.
# A None return (viewer, unset by default) means the OpenRAG role cannot be
# assigned via JWT (e.g. when the IdP only ships 3 roles).
def get_role_claim_admin() -> str:
    return os.getenv("OPENRAG_ROLE_CLAIM_ADMIN", "admin")


def get_role_claim_developer() -> str:
    return os.getenv("OPENRAG_ROLE_CLAIM_DEVELOPER", "manager")


def get_role_claim_user() -> str:
    return os.getenv("OPENRAG_ROLE_CLAIM_USER", "user")


def get_role_claim_viewer() -> str | None:
    return os.getenv("OPENRAG_ROLE_CLAIM_VIEWER")


def is_dev_role_toggle_enabled() -> bool:
    """Allow POST /users/me/dev-role for local RBAC UI testing.

    Requires ``OPENRAG_DEV_ROLE_TOGGLE=true``. Never enable in production.
    """
    raw = os.getenv("OPENRAG_DEV_ROLE_TOGGLE", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_dev_connector_policy_enabled() -> bool:
    """Local OSS dev: enforce workspace connector policy (pair with IBM theme dev UI)."""
    raw = os.getenv("OPENRAG_DEV_CONNECTOR_POLICY", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_dev_azure_blob_enabled() -> bool:
    """Local dev: enable Azure Blob connector without IBM_AUTH_ENABLED.

    Allows testing the Azure Blob connector (e.g. against Azurite) in a local
    environment where IBM auth is not configured. Never enable in production.
    Requires ``OPENRAG_DEV_AZURE_BLOB=true``.
    """
    raw = os.getenv("OPENRAG_DEV_AZURE_BLOB", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def get_connector_plugin_allowlist() -> frozenset[str]:
    """Operator allowlist of customer connector plugins to load.

    ``OPENRAG_CONNECTOR_PLUGINS`` is a comma-separated list of
    ``openrag.connectors.v1`` entry-point names (empty or unset = none). Read
    at call time: the registry resolves it once at startup, and installed
    wheels that are not listed are never imported. Names are validated by the
    registry, which fails startup on an unknown or uninstalled entry.
    """
    raw = os.getenv("OPENRAG_CONNECTOR_PLUGINS", "")
    return frozenset(name.strip() for name in raw.split(",") if name.strip())


def is_dev_aws_s3_enabled() -> bool:
    """Local dev: enable the AWS S3 connector without IBM_AUTH_ENABLED.

    Allows testing the S3 connector (e.g. against MinIO) in a local environment
    where IBM auth is not configured. Never enable in production. Requires
    ``OPENRAG_DEV_AWS_S3=true``.

    S3 was the only bucket connector with no dev bypass, so it could not be
    exercised end to end without standing up IBM auth — which is why its sync
    behaviour has historically had less real-world validation than COS's.
    """
    raw = os.getenv("OPENRAG_DEV_AWS_S3", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_dev_ibm_cos_enabled() -> bool:
    """Local dev: enable the IBM COS connector without IBM_AUTH_ENABLED.

    Allows testing the IBM COS connector (e.g. against MinIO in HMAC mode) in a
    local environment where IBM auth is not configured. Never enable in
    production. Requires ``OPENRAG_DEV_IBM_COS=true``.
    """
    raw = os.getenv("OPENRAG_DEV_IBM_COS", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_azure_blob_enabled() -> bool:
    """Feature kill switch for the Azure Blob connector (default: enabled).

    Independent of ``IBM_AUTH_ENABLED``. Set ``OPENRAG_AZURE_BLOB_ENABLED=false``
    to force-hide the connector in the UI even when IBM auth is on. When true
    (the default), availability still requires the Enterprise/SaaS gate
    (``IBM_AUTH_ENABLED``) or the ``OPENRAG_DEV_AZURE_BLOB`` dev bypass -- this
    flag is subtractive (AND-ed with that gate), not an override.
    """
    raw = os.getenv("OPENRAG_AZURE_BLOB_ENABLED", "true").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_ingest_preview_flag_enabled() -> bool:
    """Raw opt-in flag for the preview-mode ingest backend.

    Read per-call (like the other feature-flag accessors in this module) so
    runtime/test overrides of ``OPENRAG_INGEST_PREVIEW_ENABLED`` take effect
    without a restart. This is only the flag itself; run-mode gating is applied
    by ``utils.ingest_preview_flag.is_ingest_preview_enabled()``.
    """
    raw = os.getenv("OPENRAG_INGEST_PREVIEW_ENABLED", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_filter_collections_flag_enabled() -> bool:
    """Opt-in flag for adding documents to knowledge filters on ingest.

    While off, ingest requests that carry ``filter_ids`` are rejected, so no new
    collection filters are created. Saved filters that already have a ``labels``
    condition keep scoping search and chat either way. Read per-call so test and
    runtime overrides of ``OPENRAG_FILTER_COLLECTIONS_ENABLED`` take effect
    without a restart.
    """
    raw = os.getenv("OPENRAG_FILTER_COLLECTIONS_ENABLED", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_date_range_v2_flag_enabled() -> bool:
    """Raw opt-in flag for the date range v2 experience.

    Read per-call from the environment. Note that a running process does not see
    its environment change, so turning the flag off still requires a restart or
    redeploy. Run-mode gating is applied by
    ``utils.date_range_flag.is_date_range_v2_enabled()``.
    """
    raw = os.getenv("OPENRAG_DATE_RANGE_V2_ENABLED", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_url_connector_enabled() -> bool:
    """Feature flag for the managed public-website connector.

    The URL crawler is an opt-in feature while it is being rolled out. Read the
    environment per-call so test and runtime overrides are reflected by the
    connector availability, settings response, and route guard without relying
    on a value captured at module import time.
    """
    raw = os.getenv("OPENRAG_URL_CONNECTOR_ENABLED", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_tracing_flag_enabled() -> bool:
    """Opt-in flag for backend LLM/ingest/search tracing to Langfuse.

    Default off. Gates registration of the LiteLLM ``langfuse_otel`` callback in
    ``observability.tracing``; see that module for the content-capture policy.
    """
    raw = os.getenv("OPENRAG_TRACING_ENABLED", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_tracing_capture_content_flag_enabled() -> bool:
    """Opt-in to put prompts, completions, chunk text, queries and filenames in traces.

    Default off (metadata only). In SaaS run mode this alone is not enough;
    ``OPENRAG_TRACING_ALLOW_CONTENT_IN_SAAS`` must also be set.
    """
    raw = os.getenv("OPENRAG_TRACING_CAPTURE_CONTENT", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_tracing_content_allowed_in_saas() -> bool:
    """Second key required for trace content capture in SaaS run mode. Default off."""
    raw = os.getenv("OPENRAG_TRACING_ALLOW_CONTENT_IN_SAAS", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def langfuse_keys_configured() -> bool:
    """Whether both Langfuse API keys are set (shared with the Langflow container)."""
    return bool(
        os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
        and os.getenv("LANGFUSE_SECRET_KEY", "").strip()
    )


# With no host set, the Langfuse SDK defaults to Langfuse Cloud EU while
# LiteLLM's langfuse_otel defaults to Cloud US; follow the SDK.
LANGFUSE_DEFAULT_HOST = "https://cloud.langfuse.com"


def get_langfuse_host() -> str:
    """Langfuse URL for backend tracing, shared by LiteLLM's exporter and our spans.

    ``LANGFUSE_BASE_URL`` (the name Langfuse's setup steps use) first, then the
    older ``LANGFUSE_HOST`` — Langflow's precedence — else Langfuse Cloud EU.
    """
    return (
        os.getenv("LANGFUSE_BASE_URL", "").strip()
        or os.getenv("LANGFUSE_HOST", "").strip()
        or LANGFUSE_DEFAULT_HOST
    )


def is_workspace_oauth_overrides_enabled() -> bool:
    """Feature flag for workspace-level OAuth connector credential overrides.

    Default off. Gates: the admin UI + API for setting per-workspace client
    id/secret overrides on OAuth-kind connectors, resolution of those
    overrides in BaseConnector.get_client_id()/get_client_secret() (env vars
    still work either way), and the OAuth "test connection" flow. Set
    ``OPENRAG_WORKSPACE_OAUTH_OVERRIDES_ENABLED=true`` to turn it on.
    """
    raw = os.getenv("OPENRAG_WORKSPACE_OAUTH_OVERRIDES_ENABLED", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def is_cloud_context() -> bool:
    """True when connector policy and SaaS settings guards should apply."""
    from utils.run_mode_utils import is_run_mode_saas

    return IBM_AUTH_ENABLED or is_run_mode_saas() or is_dev_connector_policy_enabled()


def get_default_user_role() -> str:
    """Built-in role assigned to new users when JWT role sync is off."""
    return os.getenv("OPENRAG_DEFAULT_ROLE", "user")


def get_noauth_user_role() -> str:
    """Built-in role for the synthetic anonymous user in no-auth mode."""
    return os.getenv("OPENRAG_NOAUTH_ROLE", "admin")


def is_default_role_sync_enabled() -> bool:
    """When true, sync eligible existing users if default-role env vars change.

    Only active in ``OPENRAG_RUN_MODE=oss``. SaaS and on-prem assign roles
    via JWT sync; env-driven bulk migration is an OSS dev workflow.
    """
    from utils.run_mode_utils import is_run_mode_oss

    if not is_run_mode_oss():
        return False
    raw = os.getenv("OPENRAG_SYNC_DEFAULT_ROLE", "false").strip().lower()
    return raw in ("true", "1", "yes", "on")


def get_openrag_service_token() -> str | None:
    """Platform-issued service JWT used at startup to bootstrap the OpenSearch
    security context (admin role mapping). Read per-call — like the JWT-claim
    accessors above — so runtime/test overrides take effect without a restart."""
    return os.getenv("OPENRAG_SERVICE_TOKEN")


def get_jwt_auth_header() -> str:
    """HTTP header that may carry a gateway-forwarded JWT for /v1 (API-key)
    callers. Read per-call so tests can override via monkeypatch.setenv."""
    return os.getenv("OPENRAG_JWT_AUTH_HEADER", "Authorization")


def get_api_jwt_header() -> str:
    """Secondary, gateway-placed JWT header for the /v1 API/MCP surface only.

    The primary JWT header (``get_jwt_auth_header()``, default ``Authorization``)
    is stripped by FastMCP's get_http_headers() before an MCP tool call is
    proxied to the underlying /v1 route, so it never reaches the /v1 auth
    dependency. The gateway (Traefik) therefore authenticates the MCP/API caller
    (who supplies X-Username + X-Api-Key) and injects the minted user JWT into
    this add-on header instead, which FastMCP forwards verbatim. Read per-call so
    tests can override via monkeypatch.setenv.

    TRUST NOTE: this header is read in addition to Authorization on the /v1
    surface and is trusted as an identity source. It is gateway-managed: Traefik
    mints and injects it, and MUST strip any client-supplied value at the edge
    (standard internal-trust-header hygiene) so callers cannot forge it —
    important because claims are decode-only unless ``OPENRAG_JWT_VERIFY_SIGNATURE``
    is enabled."""
    return os.getenv("OPENRAG_API_JWT_HEADER", "X-OpenRAG-API-JWT")


def get_jwt_issuer_verify_tls() -> bool:
    """Whether to verify TLS when fetching JWT signing keys from the token's
    ``iss`` URL (``verify_jwt_from_issuer``). Defaults to false for internal
    issuers with cluster/self-signed certs; set true when the issuer uses a
    public or pod-trusted CA."""
    return os.getenv("OPENRAG_JWT_ISSUER_VERIFY_TLS", "false").strip().lower() in (
        "true",
        "1",
        "yes",
    )


def get_jwt_verify_signature() -> bool:
    """When true, verify forwarded JWTs via issuer JWKS; when false, decode
    claims only (upstream auth must have authenticated the caller)."""
    return os.getenv("OPENRAG_JWT_VERIFY_SIGNATURE", "false").strip().lower() in (
        "true",
        "1",
        "yes",
    )


DOCLING_OCR_ENGINE = os.getenv("DOCLING_OCR_ENGINE")

# Hugging Face cache root override (standard HF_HOME env var). Used to locate
# locally downloaded VLM weights; falls back to ~/.cache/huggingface when unset.
HF_HOME = os.getenv("HF_HOME")
SEGMENT_WRITE_KEY = os.getenv("SEGMENT_WRITE_KEY", "")
ENVIRONMENT = os.getenv("ENVIRONMENT", "")
PLATFORM_AUTH_DEV_MODE = os.getenv("PLATFORM_AUTH_DEV_MODE", "false").lower() in (
    "true",
    "1",
    "yes",
)
DOCLING_SERVE_VERIFY_SSL = os.getenv("DOCLING_SERVE_VERIFY_SSL", "true").lower() in (
    "true",
    "1",
    "yes",
)
# Path to a PEM CA bundle for verifying the Docling Serve TLS certificate.
# The operator mounts the interpod CA and sets this path when interpod TLS is
# enabled.  When unset, httpx's default CA bundle (certifi) is used.
DOCLING_SERVE_CA_CERT = os.getenv("DOCLING_SERVE_CA_CERT")  # e.g. /app/certs/interpod-ca/ca.crt
if DOCLING_SERVE_CA_CERT and not os.path.isfile(DOCLING_SERVE_CA_CERT):
    raise RuntimeError(f"DOCLING_SERVE_CA_CERT path does not exist: {DOCLING_SERVE_CA_CERT!r}")


# Skip the OpenSearch security context setup (roles, role mappings,
# all_access admin pin). When true, OpenRAG assumes the security context
# is managed externally (e.g., by Traefik in CPD or by a SaaS platform
# operator).
#
# Default depends on OPENRAG_RUN_MODE:
#   * saas / on_prem (CPD) -> "true" (the platform owns the security context)
#   * anything else (oss)  -> "false" (today's behaviour preserved)
# An explicit OPENRAG_SKIP_OS_SECURITY_SETUP value always wins, so an
# operator can force-enable the setup in SaaS for a one-off bootstrap.
def _resolve_skip_os_security_default() -> str:
    from utils.run_mode_utils import is_run_mode_on_prem, is_run_mode_saas

    return "true" if is_run_mode_saas() or is_run_mode_on_prem() else "false"


OPENRAG_SKIP_OS_SECURITY_SETUP = os.getenv(
    "OPENRAG_SKIP_OS_SECURITY_SETUP", _resolve_skip_os_security_default()
).lower() in ("true", "1", "yes")

# Run setup_opensearch_security once during FastAPI lifespan startup,
# using the admin username derived from OPENRAG_SERVICE_TOKEN. Intended
# for platform-managed deployments (saas / on_prem) where the platform
# issues a service token that identifies the admin user that must be
# pinned into the all_access role mapping. Default off.
#
# When this flag is true the corresponding call inside startup_tasks()
# is suppressed — bootstrap is the single source of truth on startup.
OPENRAG_BOOTSTRAP_OS_SECURITY_ON_STARTUP = os.getenv(
    "OPENRAG_BOOTSTRAP_OS_SECURITY_ON_STARTUP", "false"
).lower() in ("true", "1", "yes")

# Reconcile replica counts on existing OpenRAG indices at startup so they match
# OPENSEARCH_NUMBER_OF_REPLICAS. Defaults to true for production (multi-node)
# deployments; single-node dev (docker-compose) overrides it to false.
OPENRAG_ENSURE_INDEX_REPLICAS_ON_STARTUP = os.getenv(
    "OPENRAG_ENSURE_INDEX_REPLICAS_ON_STARTUP", "true"
).lower() in ("true", "1", "yes")

# Enable FastAPI's `debug` mode (verbose tracebacks in HTTP error responses
# on the FastAPI app instance). Named explicitly so it isn't confused with
# logging-level "debug" or other unrelated debug flags.
#
# Default behavior:
#   * If FASTAPI_DEBUG is set explicitly (true/false), that wins.
#   * Otherwise, defaults to True when LOG_LEVEL=DEBUG (developer is already
#     opting into verbose output), False otherwise. This gives `LOG_LEVEL=DEBUG`
#     in .env a single-knob "dev mode" effect without forcing it on in prod.
_fastapi_debug_default = "true" if os.getenv("LOG_LEVEL", "INFO").upper() == "DEBUG" else "false"
FASTAPI_DEBUG = os.getenv("FASTAPI_DEBUG", _fastapi_debug_default).lower() in (
    "true",
    "1",
    "yes",
)

# Whether uvicorn emits an access log line per HTTP request. On by
# default; flip via ACCESS_LOG=false (e.g. when fronted by a load balancer
# that already logs requests, or to reduce log noise in CI).
ACCESS_LOG_ENABLED = os.getenv("ACCESS_LOG", "true").lower() in ("true", "1", "yes")

# Number of uvicorn worker processes to allow. Multi-worker is currently
# unsupported because the RBAC permission cache and the OAuth-subject→DB-id
# cache are per-process; the lifespan startup hook hard-fails if this is >1
# until the cache moves to a shared backend (Redis).
UVICORN_WORKER_COUNT = get_env_int("UVICORN_WORKERS", 1)

# Backend for the in-process RBAC permission cache. Only "memory" is wired
# today; the lifespan hook rejects anything else.
RBAC_CACHE_BACKEND = os.getenv("CACHE_BACKEND", "memory").lower()

# TTL (seconds) for cached RBAC permission lookups. Stale permissions can
# linger for up to this many seconds after a role mutation.
RBAC_PERMISSION_CACHE_TTL_SECONDS = get_env_int("OPENRAG_PERM_CACHE_TTL", 60)

# TTL (seconds) for cached upstream group memberships used when minting
# OpenSearch JWTs. Defaults to 0 so group membership changes are resolved per
# request unless an operator explicitly accepts bounded staleness.
GROUP_ACL_CACHE_TTL_SECONDS = get_env_int("OPENRAG_GROUP_ACL_CACHE_TTL", 0)

# Minimum interval (seconds) between DLS principal lookup-index refreshes for
# the same effective OpenSearch user. This bounds connector directory calls and
# lookup-index writes on authenticated request paths. Group/alias changes can be
# stale for up to this many seconds; set to 0 for strict per-request refresh.
DLS_PRINCIPAL_REFRESH_TTL_SECONDS = get_env_int("OPENRAG_DLS_PRINCIPAL_REFRESH_TTL", 60)

ACL_PRINCIPAL_LABELS_MAPPING = {
    "type": "object",
    "properties": {
        "principal": {"type": "keyword"},
        "kind": {"type": "keyword"},
        "provider": {"type": "keyword"},
        "display_name": {"type": "keyword"},
        "email": {"type": "keyword"},
        "external_id": {"type": "keyword"},
        # Display only (DLS never reads labels): whether the principal was
        # granted directly, and the group principals access came through.
        "direct": {"type": "boolean"},
        "via": {"type": "keyword"},
    },
}

# TTL (seconds) for the in-process JWT claims cache. A cached entry is also
# checked against the token's own `exp` claim on every hit, so a revoked token
# can linger at most min(this value, token_remaining_lifetime) seconds.
JWT_CLAIMS_CACHE_TTL_SECONDS = get_env_int("OPENRAG_JWT_CACHE_TTL", 60)

# Maximum number of distinct tokens kept in the JWT claims cache.
# Each entry holds ~1 KB of claim data; 1024 entries ≈ 1 MB.
JWT_CLAIMS_CACHE_MAX_SIZE = get_env_int("OPENRAG_JWT_CACHE_MAXSIZE", 1024)

# TTL (seconds) for the in-process provider health-check response cache.
# The banner polls GET /api/provider/health every 5-30 s per browser tab;
# caching coalesces concurrent identical calls so watsonx round-trips are
# not fanned out. Must be >= 1; non-positive values fall back to the default.
_raw_phc_ttl = get_env_int("OPENRAG_PROVIDER_HEALTH_TTL", 10)
PROVIDER_HEALTH_CACHE_TTL_SECONDS = _raw_phc_ttl if _raw_phc_ttl > 0 else 10

# Docling service URL configuration
# Priority:
# 1. DOCLING_SERVE_URL environment variable
# 2. Auto-detected host (container gateway, host.docker.internal, or localhost)
_docling_url_override = os.getenv("DOCLING_SERVE_URL")
if _docling_url_override:
    DOCLING_SERVE_URL = _docling_url_override.rstrip("/")
    # For health display / logging
    DOCLING_HOST_IP = _docling_url_override
    logger.info("Using DOCLING_SERVE_URL override: %s", DOCLING_SERVE_URL)
else:
    DOCLING_HOST_IP = determine_docling_host()
    DOCLING_SERVE_URL = f"http://{DOCLING_HOST_IP}:5001"
    logger.info("Auto-detected Docling host: %s (URL: %s)", DOCLING_HOST_IP, DOCLING_SERVE_URL)


def _docling_tls_kwargs() -> dict[str, Any]:
    """httpx TLS kwargs for outbound backend -> Docling Serve connections.

    One-way TLS only: the backend verifies Docling's server certificate but
    does NOT present a client certificate (no mTLS on this leg, by design),
    so unlike _langflow_tls_kwargs() there is no load_cert_chain() here.

    Only when verification is on and DOCLING_SERVE_CA_CERT is set does this
    build an SSLContext trusting that CA.  Otherwise the bool is passed through
    unchanged, so httpx keeps its default behaviour (certifi when true).
    """
    if DOCLING_SERVE_VERIFY_SSL and DOCLING_SERVE_CA_CERT:
        return {"verify": ssl.create_default_context(cafile=DOCLING_SERVE_CA_CERT)}
    return {"verify": DOCLING_SERVE_VERIFY_SSL}


def get_langflow_docling_url() -> str:
    """Docling Serve URL for Langflow to use.

    Uses DOCLING_SERVE_URL env var if set, otherwise defaults to
    http://host.docker.internal:5001 so Langflow running inside a container
    can reach docling-serve on the host.
    """
    return os.getenv("DOCLING_SERVE_URL", "http://host.docker.internal:5001")


# Ingestion configuration
DISABLE_INGEST_WITH_LANGFLOW = os.getenv("DISABLE_INGEST_WITH_LANGFLOW", "false").lower() in (
    "true",
    "1",
    "yes",
)

# Generate nudges (suggested prompts) with one LLM gateway call instead of the
# Langflow nudges flow. Part of running OpenRAG without Langflow.
DISABLE_NUDGES_WITH_LANGFLOW = os.getenv("DISABLE_NUDGES_WITH_LANGFLOW", "false").lower() in (
    "true",
    "1",
    "yes",
)


def is_langflow_env_disabled() -> bool:
    """Whether deployment configuration makes Langflow unavailable.

    The master switch is intentionally stronger than the legacy feature flags.
    The legacy trio remains supported as a backwards-compatible no-Langflow
    deployment declaration.
    """

    return DISABLE_LANGFLOW or (
        DISABLE_CHAT_WITH_LANGFLOW and DISABLE_INGEST_WITH_LANGFLOW and DISABLE_NUDGES_WITH_LANGFLOW
    )


def is_langflow_disabled(config=None) -> bool:
    """Whether this process must avoid every Langflow dependency."""

    if is_langflow_env_disabled():
        return True
    if config is None:
        config = get_openrag_config()
    return getattr(config, "disable_langflow", False) is True


def embedding_overflow_policy() -> str:
    """What the gateway does with an embedding input the model rejects as too long.

    ``average`` (the default) embeds the input in pieces and returns their
    averaged vector, so the caller still gets one vector per input. ``error``
    returns the provider's rejection as a 400 instead.
    """
    raw = os.getenv("OPENRAG_EMBEDDING_OVERFLOW_POLICY", "").strip().lower()
    return "error" if raw == "error" else "average"


# Show the "+" file upload button in the chat input
OPENRAG_INGEST_VIA_CHAT = os.getenv("OPENRAG_INGEST_VIA_CHAT", "false").lower() in (
    "true",
    "1",
    "yes",
)

# Show per-upload ingest settings (chunk size, overlap, OCR, etc.) in cloud picker flows
OPENRAG_SHOW_PROVIDER_INGEST_SETTINGS = os.getenv(
    "OPENRAG_SHOW_PROVIDER_INGEST_SETTINGS", "false"
).lower() in ("true", "1", "yes")

# Show the "Advanced Vision Model (VLM) Settings" section in ingest settings.
# On by default; set to "false" to hide the VLM UI (kill switch — the backend
# VLM settings endpoints stay functional either way).
OPENRAG_SHOW_VLM_SETTINGS = os.getenv("OPENRAG_SHOW_VLM_SETTINGS", "true").lower() in (
    "true",
    "1",
    "yes",
)

# Show the "Make documents available to all users" (shared) toggle for COS bucket
# ingestion, independent of OPENRAG_SHOW_PROVIDER_INGEST_SETTINGS. Deployments that
# hide the general per-upload ingest tuning knobs (e.g. SaaS) still get just this
# toggle. On by default; set to "false" to hide it.
OPENRAG_SHOW_SHARED_UPLOAD_TOGGLE = os.getenv(
    "OPENRAG_SHOW_SHARED_UPLOAD_TOGGLE", "true"
).lower() in ("true", "1", "yes")

# Ingest sample data configuration
INGEST_SAMPLE_DATA = os.getenv("INGEST_SAMPLE_DATA", "true").lower() in ("true", "1", "yes")

# Default OpenRAG docs sample ingestion source
# - "url": crawl DEFAULT_DOCS_URL with URL ingestion flow
# - "files": ingest files from the openrag-documents directory

DEFAULT_DOCS_INGEST_SOURCE = os.getenv("DEFAULT_DOCS_INGEST_SOURCE", "url").lower()
DEFAULT_DOCS_URL = os.getenv("DEFAULT_DOCS_URL", "https://docs.openr.ag/")
# TODO: Enable this when the flow is updated to use the new variables

DEFAULT_DOCS_CRAWL_DEPTH = get_env_int("DEFAULT_DOCS_CRAWL_DEPTH", 2)

FETCH_OPENRAG_DOCS_AT_STARTUP = os.getenv("FETCH_OPENRAG_DOCS_AT_STARTUP", "false").lower() in (
    "true",
    "1",
    "yes",
)

# Maximum number of files to upload / ingest (in batch) per task when adding knowledge via folder
UPLOAD_BATCH_SIZE = get_env_int("UPLOAD_BATCH_SIZE", 25)

# Largest accepted upload, in mebibytes. Enforced before a task is created and
# again before the file is posted to Docling Serve. This does not raise the
# body limit on the proxy in front of docling-serve; set it to that proxy's
# real limit when the proxy cannot be changed. Unset stays at 100. A value that
# is set but not a positive integer is logged and replaced with 100.
OPENRAG_MAX_UPLOAD_MB = max_upload_mb_from_env(os.getenv("OPENRAG_MAX_UPLOAD_MB"))

# Langflow HTTP timeout configuration (in seconds)
# For large documents (300+ pages), ingestion can take 30+ minutes
# Default: 40 minutes total, 40 minutes read timeout
LANGFLOW_TIMEOUT = get_env_float("LANGFLOW_TIMEOUT", 2400.0)  # 40 minutes
LANGFLOW_CONNECT_TIMEOUT = get_env_float("LANGFLOW_CONNECT_TIMEOUT", 30.0)  # 30 seconds
# Retries for transient Langflow HTTP failures (disconnects, 502/503/504).
# Only idempotent requests are replayed after the server may have acted on
# them; see `_retryable_langflow_statuses`.
LANGFLOW_REQUEST_RETRIES = get_env_int("LANGFLOW_REQUEST_RETRIES", 2)

#: RFC 9110 §9.2.2 idempotent methods: repeating one leaves the server in the
#: same state, so a failure after the request was sent can be replayed safely.
_IDEMPOTENT_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
#: Statuses retried for any method, because they arrive before the request is
#: processed: 429 is a rate-limit rejection, and a 503 from Langflow itself is
#: emitted before processing. RFC 9110 does not guarantee this for 503 in
#: general: a proxy in front of Langflow (for example Envoy's "reset before
#: headers") can send one after forwarding the request. This relies on the
#: backend reaching Langflow directly, as it does in compose and over a
#: Kubernetes Service with no service mesh.
_LANGFLOW_ALWAYS_RETRYABLE_STATUSES = frozenset({429, 503})
#: Statuses that can arrive *after* the server acted. Langflow answers 500 when
#: a flow run's graph fails, so replaying `POST /api/v1/run` re-executes the
#: whole flow (re-embedding, re-polling a Docling task that has since been
#: deleted) and the replay's error masks the original one.
_LANGFLOW_IDEMPOTENT_ONLY_STATUSES = frozenset({408, 500, 502, 504})
#: Transport errors raised before the request reached the server.
_LANGFLOW_PRE_SEND_ERRORS: tuple[type[httpx.RequestError], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
)


def _is_idempotent_request(method: str, idempotent: bool | None) -> bool:
    """Whether a request may be replayed after the server could have acted on it."""
    if idempotent is not None:
        return idempotent
    return (method or "").upper() in _IDEMPOTENT_HTTP_METHODS


def _retryable_langflow_statuses(idempotent: bool) -> frozenset[int]:
    """HTTP statuses worth retrying for a request of the given idempotency."""
    if idempotent:
        return _LANGFLOW_ALWAYS_RETRYABLE_STATUSES | _LANGFLOW_IDEMPOTENT_ONLY_STATUSES
    return _LANGFLOW_ALWAYS_RETRYABLE_STATUSES


def _is_retry_safe_transport_error(exc: httpx.RequestError, idempotent: bool) -> bool:
    """Whether a transport error may be retried without risking a double execution.

    A read timeout or dropped connection can happen after Langflow started a
    flow run; only connection-phase failures prove the request was never seen.
    """
    return idempotent or isinstance(exc, _LANGFLOW_PRE_SEND_ERRORS)


# Per-file processing timeout for document ingestion tasks (in seconds)
# Should be >= LANGFLOW_TIMEOUT to allow long-running ingestion to complete
# Default: 3600 seconds (60 minutes)
INGESTION_TIMEOUT = get_env_int("INGESTION_TIMEOUT", 3600)
LANGFLOW_INGEST_CALLBACK_TTL_SECONDS = get_env_int(
    "LANGFLOW_INGEST_CALLBACK_TTL_SECONDS",
    INGESTION_TIMEOUT + 300,
)
LANGFLOW_INGEST_CALLBACK_BATCH_SIZE = get_env_int("LANGFLOW_INGEST_CALLBACK_BATCH_SIZE", 100)


def get_langflow_llm_proxy_ttl_seconds() -> int:
    """TTL for the Langflow → OpenRAG LLM hop token.

    Defaults to the ingest-callback TTL so one Langflow ingest run can call
    embeddings for the whole document. Override with LANGFLOW_LLM_PROXY_TTL_SECONDS.
    """
    return get_env_int(
        "LANGFLOW_LLM_PROXY_TTL_SECONDS",
        LANGFLOW_INGEST_CALLBACK_TTL_SECONDS,
    )


OPENSEARCH_JWT_TTL_BUFFER_SECONDS = 300


def get_opensearch_jwt_ttl_seconds() -> int:
    """Return the effective short-lived OpenSearch JWT TTL."""
    return get_env_int(
        "OPENRAG_OPENSEARCH_JWT_TTL",
        INGESTION_TIMEOUT + OPENSEARCH_JWT_TTL_BUFFER_SECONDS,
    )


# Two-phase ingestion: backend-side Docling polling configuration.
# Controls how the OpenRAG backend waits for Docling Serve to finish converting
# a document before invoking the Langflow ingestion flow. Decoupling this poll
# from Langflow keeps Langflow execution slots free during long Docling jobs.
# When ENABLE_BACKEND_DOCLING_POLLING is false, the backend submits to Docling
# and immediately invokes Langflow with the task_id; Langflow's DoclingRemote
# component then polls Docling itself (legacy single-call behavior).
ENABLE_BACKEND_DOCLING_POLLING = os.getenv("ENABLE_BACKEND_DOCLING_POLLING", "true").lower() in (
    "true",
    "1",
    "yes",
)
DOCLING_POLL_INTERVAL_SECONDS = get_env_float("DOCLING_POLL_INTERVAL_SECONDS", 3.0)
DOCLING_POLL_MAX_SECONDS = get_env_int("DOCLING_POLL_MAX_SECONDS", 1800)
DOCLING_POLL_MAX_INTERVAL_SECONDS = get_env_float("DOCLING_POLL_MAX_INTERVAL_SECONDS", 30.0)
DOCLING_POLL_BACKOFF_FACTOR = get_env_float("DOCLING_POLL_BACKOFF_FACTOR", 1.5)
DOCLING_POLL_TRANSIENT_RETRIES = get_env_int("DOCLING_POLL_TRANSIENT_RETRIES", 5)
DOCLING_ERROR_DETAIL_MAX_LENGTH = get_env_int("DOCLING_ERROR_DETAIL_MAX_LENGTH", 500)


def is_no_auth_mode():
    """Check if we're running in no-auth mode (OAuth credentials missing)"""
    if IBM_AUTH_ENABLED:
        return False  # IBM cookie auth is a valid auth mode (variable name kept for now as per instructions)
    result = not (GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET)
    return result


# Webhook configuration - must be set to enable webhooks
WEBHOOK_BASE_URL = os.getenv("WEBHOOK_BASE_URL")  # No default - must be explicitly configured

# Legacy per-connector webhook URL override (takes precedence over WEBHOOK_BASE_URL).
# If set, it must end in /connectors/google_drive/webhook.
#
# Drive watch addresses resolve config webhook_url -> this var -> WEBHOOK_BASE_URL
# (google_drive/connector.py _resolve_webhook_address). Watches registered against
# the legacy /connectors/google/webhook path (e.g. via a stale webhook_url persisted
# in connections.json) are tolerated by LEGACY_WEBHOOK_TYPE_ALIASES in api/connectors.py;
# the real fix is correcting the stored webhook_url (e.g. reconnect the data source).
GOOGLE_DRIVE_WEBHOOK_URL = os.getenv("GOOGLE_DRIVE_WEBHOOK_URL")

# Webhook subscription renewal: how often to check, and how close to expiry a
# subscription must be before it is renewed. Google Drive channels live ~24h,
# Microsoft Graph subscriptions 3 days; 6h checks with a 12h threshold give at
# least two renewal opportunities before either expires.
_raw_webhook_renewal_interval = get_env_int("WEBHOOK_RENEWAL_INTERVAL_SECONDS", 6 * 3600)
WEBHOOK_RENEWAL_INTERVAL_SECONDS = max(60, _raw_webhook_renewal_interval)
_raw_webhook_renewal_threshold = get_env_int("WEBHOOK_RENEWAL_THRESHOLD_SECONDS", 12 * 3600)
WEBHOOK_RENEWAL_THRESHOLD_SECONDS = max(60, _raw_webhook_renewal_threshold)

# OAuth callback broker URL -- when set, Google (and other providers) redirect
# here instead of directly to the frontend.  The broker then forwards to the
# actual frontend origin that is carried in the OAuth state parameter.
OAUTH_BROKER_URL = os.getenv("OAUTH_BROKER_URL")


def _get_min_env_int(key: str, default: int, minimum: int) -> int:
    """Read an integer env var, clamped to a minimum valid value."""
    return max(get_env_int(key, default), minimum)


# OpenSearch configuration
VECTOR_DIM = 1536
KNN_EF_CONSTRUCTION = 100
KNN_M = 16
OPENSEARCH_NUMBER_OF_SHARDS = _get_min_env_int("OPENRAG_OPENSEARCH_NUMBER_OF_SHARDS", 2, 1)
OPENSEARCH_NUMBER_OF_REPLICAS = _get_min_env_int("OPENRAG_OPENSEARCH_NUMBER_OF_REPLICAS", 2, 0)

INDEX_BODY = {
    "settings": {
        "index": {"knn": True},
        "number_of_shards": OPENSEARCH_NUMBER_OF_SHARDS,
        "number_of_replicas": OPENSEARCH_NUMBER_OF_REPLICAS,
    },
    "mappings": {
        "properties": {
            "document_id": {"type": "keyword"},
            "filename": {"type": "keyword"},
            "mimetype": {"type": "keyword"},
            "page": {"type": "integer"},
            "text": {"type": "text"},
            # Legacy field - kept for backward compatibility
            # New documents will use chunk_embedding_{model_name} fields
            "chunk_embedding": build_knn_vector_field(VECTOR_DIM),
            # Track which embedding model was used for this chunk
            "embedding_model": {"type": "keyword"},
            "source_url": {"type": "keyword"},
            "connector_type": {"type": "keyword"},
            "record_kind": {"type": "keyword"},
            "web_source_id": {"type": "keyword"},
            "web_page_id": {"type": "keyword"},
            "web_page_depth": {"type": "integer"},
            "web_child_count": {"type": "integer"},
            "root_source_url": {"type": "keyword"},
            "canonical_url": {"type": "keyword"},
            "status": {"type": "keyword"},
            "error": {"type": "text"},
            "ingest_run_id": {"type": "keyword"},
            "connector_file_id": {"type": "keyword"},
            # Object-store entity tag of the source file, for sync change detection.
            "content_etag": {"type": "keyword"},
            # General-purpose labels, e.g. collection:<filter id> for filter membership.
            "labels": {"type": "keyword"},
            "owner": {"type": "keyword"},
            "allowed_users": {"type": "keyword"},
            "allowed_groups": {"type": "keyword"},
            "allowed_principals": {"type": "keyword"},
            "allowed_principal_labels": ACL_PRINCIPAL_LABELS_MAPPING,
            "user_permissions": {"type": "object"},
            "group_permissions": {"type": "object"},
            "created_time": {"type": "date"},
            "modified_time": {"type": "date"},
            "indexed_time": {"type": "date"},
            "metadata": {"type": "object"},
        }
    },
}

DLS_PRINCIPAL_INDEX_NAME = "openrag_dls_principals"
DLS_PRINCIPAL_INDEX_BODY: dict[str, Any] = {
    "settings": {
        "index": {
            "number_of_replicas": OPENSEARCH_NUMBER_OF_REPLICAS,
            "number_of_shards": OPENSEARCH_NUMBER_OF_SHARDS,
        },
    },
    "mappings": {
        "properties": {
            "user_name": {"type": "keyword"},
            "auth_user_id": {"type": "keyword"},
            "auth_email": {"type": "keyword"},
            "provider": {"type": "keyword"},
            "principals": {"type": "keyword"},
            "principal_labels": ACL_PRINCIPAL_LABELS_MAPPING,
            "updated_at": {"type": "date"},
        }
    },
}

# API Keys index for public API authentication
API_KEYS_INDEX_NAME = "api_keys"
API_KEYS_INDEX_BODY = {
    "settings": {
        "number_of_shards": OPENSEARCH_NUMBER_OF_SHARDS,
        "number_of_replicas": OPENSEARCH_NUMBER_OF_REPLICAS,
    },
    "mappings": {
        "properties": {
            "key_id": {"type": "keyword"},
            "key_hash": {"type": "keyword"},  # Keyed digest, never store plaintext
            "key_prefix": {"type": "keyword"},  # First 8 chars for display (e.g., "orag_abc1")
            "user_id": {"type": "keyword"},
            "user_email": {"type": "keyword"},
            "name": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
            "created_at": {"type": "date"},
            "last_used_at": {"type": "date"},
            "revoked": {"type": "boolean"},
        }
    },
}

MCP_URL_PATTERNS = ("/mcp", "/streamable", "/api/v2/mcp")

# Convenience base URL for Langflow REST API
LANGFLOW_BASE_URL = f"{LANGFLOW_URL}/api/v1"


async def get_langflow_api_key(force_regenerate: bool = False):
    """Get the Langflow API key, generating one if needed.

    Args:
        force_regenerate: If True, generates a new key even if one is cached.
                          Used when a request fails with 401/403 to get a fresh key.
    """
    global LANGFLOW_KEY

    logger.debug(
        "get_langflow_api_key called",
        current_key_present=bool(LANGFLOW_KEY),
        force_regenerate=force_regenerate,
    )

    # If we have a cached key and not forcing regeneration, return it
    if LANGFLOW_KEY and not force_regenerate:
        return LANGFLOW_KEY

    # If forcing regeneration, clear the cached key
    if force_regenerate and LANGFLOW_KEY:
        logger.warning("[LF] Forcing Langflow API key regeneration due to auth failure")
        LANGFLOW_KEY = None

    try:
        logger.info("Generating Langflow API key")
        max_attempts = get_env_int("LANGFLOW_KEY_RETRIES", 15)
        delay_seconds = get_env_float("LANGFLOW_KEY_RETRY_DELAY", 2.0)

        async with httpx.AsyncClient(timeout=10.0, **_langflow_tls_kwargs()) as client:
            for attempt in range(1, max_attempts + 1):
                try:
                    access_token = None
                    auto_login_disabled = False

                    # Check /auto_login endpoint to discover if auto login is enabled in Langflow
                    try:
                        auto_login_response = await client.get(f"{LANGFLOW_URL}/api/v1/auto_login")
                        if auto_login_response.status_code == 200:
                            access_token = auto_login_response.json().get("access_token")
                            if access_token:
                                logger.info(
                                    "Langflow auto_login is enabled; acquired access token via /auto_login"
                                )
                        elif auto_login_response.status_code in (401, 403, 404):
                            auto_login_disabled = True
                        else:
                            auto_login_response.raise_for_status()
                    except (httpx.HTTPStatusError, httpx.RequestError):
                        raise
                    except Exception as e:
                        logger.debug("Failed probing Langflow /auto_login", error=str(e))

                    # If auto_login token is not available, use superuser credentials login
                    if not access_token:
                        username = LANGFLOW_SUPERUSER
                        password = LANGFLOW_SUPERUSER_PASSWORD

                        if LANGFLOW_AUTO_LOGIN and (not username or not password):
                            logger.info(
                                "LANGFLOW_AUTO_LOGIN is enabled, using default langflow/langflow credentials"
                            )
                            username = username or "langflow"
                            password = password or "langflow"

                        if not username or not password:
                            if auto_login_disabled:
                                logger.warning(
                                    "Auto-login is disabled in Langflow and superuser credentials not set, skipping API key generation"
                                )
                                return None
                            else:
                                raise httpx.RequestError(
                                    "Auto-login token unavailable and superuser credentials not set"
                                )

                        # Login to get access token
                        login_response = await client.post(
                            f"{LANGFLOW_URL}/api/v1/login",
                            headers={"Content-Type": "application/x-www-form-urlencoded"},
                            data={
                                "username": username,
                                "password": password,
                            },
                        )
                        login_response.raise_for_status()
                        access_token = login_response.json().get("access_token")
                        if not access_token:
                            raise KeyError("access_token")

                    # Create API key
                    api_key_response = await client.post(
                        f"{LANGFLOW_URL}/api/v1/api_key/",
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {access_token}",
                        },
                        json={"name": "openrag-auto-generated"},
                    )
                    api_key_response.raise_for_status()
                    api_key = api_key_response.json().get("api_key")
                    if not api_key:
                        raise KeyError("api_key")

                    # Validate the API key works
                    validation_response = await client.get(
                        f"{LANGFLOW_URL}/api/v1/users/whoami",
                        headers={"x-api-key": api_key},
                    )
                    if validation_response.status_code == 200:
                        LANGFLOW_KEY = api_key
                        logger.info(
                            "Successfully generated and validated Langflow API key",
                            key_prefix=api_key[:8],
                        )
                        return api_key
                    else:
                        logger.error(
                            "Generated API key validation failed",
                            status_code=validation_response.status_code,
                        )
                        raise ValueError(
                            f"API key validation failed: {validation_response.status_code}"
                        )
                except (httpx.HTTPStatusError, httpx.RequestError, KeyError) as e:
                    logger.warning(
                        "Attempt to generate Langflow API key failed",
                        attempt=attempt,
                        max_attempts=max_attempts,
                        error=str(e),
                    )
                    if attempt < max_attempts:
                        await asyncio.sleep(delay_seconds)
                    else:
                        raise

    except (httpx.HTTPStatusError, httpx.RequestError) as e:
        logger.error("Failed to generate Langflow API key", error=str(e))
        return None
    except KeyError as e:
        logger.error("Unexpected response format from Langflow", missing_field=str(e))
        return None
    except Exception as e:
        logger.error("Unexpected error generating Langflow API key", error=str(e))
        return None


class AppClients:
    def __init__(self):
        self.opensearch = None
        self.langflow_client = None
        self.langflow_http_client = None
        self._patched_async_client = None  # Private attribute - single client for all providers
        self._client_init_lock = threading.Lock()  # Lock for thread-safe initialization
        self.docling_http_client = None
        self._docling_service = None

    async def initialize(self):
        from utils.run_mode_utils import (
            get_run_mode,
            is_run_mode_on_prem,
            is_run_mode_saas,
        )

        # Credentials for the global (backend-owned) writer client, by run mode:
        #   saas/on_prem -> platform service token (JWT); required, raises if unset
        #   oss          -> OpenSearch basic auth
        if is_run_mode_saas() or is_run_mode_on_prem():
            service_token = get_openrag_service_token()
            if not service_token:
                raise RuntimeError(
                    "OPENRAG_SERVICE_TOKEN is required to initialize the global "
                    f"OpenSearch writer client in {get_run_mode()} mode."
                )
            logger.info(
                f"Initializing global OpenSearch writer client: {get_run_mode()} mode, "
                "using platform service token"
            )
            self.opensearch = self.create_opensearch_client_from_jwt(service_token)
        else:
            logger.info(
                "Initializing global OpenSearch writer client: oss mode, "
                "using OpenSearch basic auth"
            )
            self.opensearch = self.create_basic_opensearch_client(
                get_opensearch_username(), get_opensearch_password()
            )

        # Initialize patched OpenAI client if API key is available
        # This allows the app to start even if OPENAI_API_KEY is not set yet
        # (e.g., when it will be provided during onboarding)
        # The property will handle lazy initialization with probe when first accessed
        openai_key = os.getenv("OPENAI_API_KEY")
        if openai_key:
            logger.info(
                "OpenAI API key found in environment - will be initialized lazily on first use with HTTP/2 probe"
            )
        else:
            logger.info(
                "OpenAI API key not found in environment - will be initialized on first use if needed"
            )

        # Initialize docling-serve HTTP client for document conversion
        self._create_docling_http_client()

        # Eagerly initialize DoclingService to ensure thread-safety
        from services.docling_service import DoclingService

        self._docling_service = DoclingService(httpx_client=self.docling_http_client)

        if is_langflow_disabled():
            logger.info("Langflow disabled; skipping Langflow client setup")
            return self

        # Initialize Langflow HTTP client with extended timeouts for large documents
        # Must be created before wait_for_langflow / get_langflow_api_key
        # Use explicit timeout configuration to handle large PDF ingestion (300+ pages)
        self._create_langflow_http_client()

        # Wait for Langflow to be healthy before generating API key
        from utils.langflow_utils import wait_for_langflow

        await wait_for_langflow(langflow_http_client=self.langflow_http_client)

        # Generate Langflow API key now that Langflow is confirmed ready
        await get_langflow_api_key()

        # Initialize Langflow client with generated/provided API key
        if LANGFLOW_KEY and self.langflow_client is None:
            try:
                if not OPENSEARCH_PASSWORD and not IBM_AUTH_ENABLED:
                    raise ValueError("OPENSEARCH_PASSWORD is not set")
                else:
                    await self.ensure_langflow_client()
                    # Note: OPENSEARCH_PASSWORD global variable should be created automatically
                    # via LANGFLOW_VARIABLES_TO_GET_FROM_ENVIRONMENT in docker-compose
                    logger.info(
                        "Langflow client initialized - OPENSEARCH_PASSWORD should be available via environment variables"
                    )
            except Exception as e:
                logger.warning("Failed to initialize Langflow client", error=str(e))
                self.langflow_client = None
        if self.langflow_client is None:
            logger.warning("No Langflow client initialized yet, will attempt later on first use")

        return self

    def _create_docling_http_client(self):
        """Create a new AsyncClient for Docling bound to the currently running event loop."""
        self.docling_http_client = httpx.AsyncClient(
            **_docling_tls_kwargs(),
            timeout=httpx.Timeout(
                timeout=INGESTION_TIMEOUT,
                connect=30.0,
                read=INGESTION_TIMEOUT,
                write=30.0,
                pool=30.0,
            ),
        )
        return self.docling_http_client

    def _ensure_docling_http_client(self):
        """Ensure docling_http_client is initialized and not closed."""
        if self.docling_http_client is None or self.docling_http_client.is_closed:
            return self._create_docling_http_client()
        return self.docling_http_client

    def _create_langflow_http_client(self):
        """Create a new AsyncClient for Langflow bound to the currently running event loop."""
        self.langflow_http_client = httpx.AsyncClient(
            base_url=LANGFLOW_URL,
            **_langflow_tls_kwargs(),
            timeout=httpx.Timeout(
                timeout=LANGFLOW_TIMEOUT,  # Total timeout
                connect=LANGFLOW_CONNECT_TIMEOUT,  # Connection timeout
                read=LANGFLOW_TIMEOUT,  # Read timeout (most important for large PDFs)
                write=LANGFLOW_CONNECT_TIMEOUT,  # Write timeout
                pool=LANGFLOW_CONNECT_TIMEOUT,  # Pool timeout
            ),
        )
        logger.info(
            "Initialized Langflow HTTP client with extended timeouts",
            timeout_seconds=LANGFLOW_TIMEOUT,
            connect_timeout_seconds=LANGFLOW_CONNECT_TIMEOUT,
        )
        return self.langflow_http_client

    def _ensure_langflow_http_client(self):
        """Ensure langflow_http_client is initialized and not closed."""
        if self.langflow_http_client is None or self.langflow_http_client.is_closed:
            return self._create_langflow_http_client()
        return self.langflow_http_client

    async def ensure_langflow_client(self):
        """Ensure Langflow client exists; try to generate key and create client lazily."""
        if is_langflow_disabled():
            return None
        if self.langflow_client is not None:
            return self.langflow_client
        # Try generating key again (with retries)
        await get_langflow_api_key()
        if LANGFLOW_KEY and self.langflow_client is None:
            try:
                # Dedicated http_client (not self.langflow_http_client) so this
                # AsyncOpenAI instance owns its own connection lifecycle; both
                # are closed independently in cleanup().
                self.langflow_client = AsyncOpenAI(
                    base_url=f"{LANGFLOW_URL}/api/v1",
                    api_key=LANGFLOW_KEY,
                    http_client=httpx.AsyncClient(**_langflow_tls_kwargs()),
                )
                logger.info("Langflow client initialized on-demand")
            except Exception as e:
                logger.error("Failed to initialize Langflow client on-demand", error=str(e))
                self.langflow_client = None
        return self.langflow_client

    @property
    def patched_async_client(self):
        """
        Property that ensures OpenAI client is initialized on first access.
        This allows lazy initialization so the app can start without an API key.

        The client is patched with LiteLLM support to handle multiple providers.
        All provider credentials are loaded into environment for LiteLLM routing.

        Note: The client is a long-lived singleton that should be closed via cleanup().
        Thread-safe via lock to prevent concurrent initialization attempts.
        """
        # Quick check without lock
        if self._patched_async_client is not None:
            return self._patched_async_client

        # Use lock to ensure only one thread initializes
        with self._client_init_lock:
            # Double-check after acquiring lock
            if self._patched_async_client is not None:
                return self._patched_async_client

            # Load all provider credentials into environment for LiteLLM
            # LiteLLM routes based on model name prefixes (openai/, ollama/, watsonx/, etc.)
            try:
                config = get_openrag_config()

                # Set OpenAI credentials
                if config.providers.openai.api_key:
                    os.environ["OPENAI_API_KEY"] = config.providers.openai.api_key
                    logger.debug("Loaded OpenAI API key from config")
                elif not os.environ.get("OPENAI_API_KEY"):
                    # Provide dummy key to satisfy AsyncOpenAI constructor;
                    # LiteLLM/MCP will handle routing to other providers if needed.
                    os.environ["OPENAI_API_KEY"] = "no-key-required"
                    logger.debug("Using dummy OpenAI API key to satisfy client constructor")

                # Set Anthropic credentials
                if config.providers.anthropic.api_key:
                    os.environ["ANTHROPIC_API_KEY"] = config.providers.anthropic.api_key
                    logger.debug("Loaded Anthropic API key from config")

                # Set WatsonX credentials
                if config.providers.watsonx.api_key:
                    os.environ["WATSONX_API_KEY"] = config.providers.watsonx.api_key
                if config.providers.watsonx.endpoint:
                    os.environ["WATSONX_ENDPOINT"] = config.providers.watsonx.endpoint
                    os.environ["WATSONX_API_BASE"] = (
                        config.providers.watsonx.endpoint
                    )  # LiteLLM expects this name
                if config.providers.watsonx.project_id:
                    os.environ["WATSONX_PROJECT_ID"] = config.providers.watsonx.project_id
                if config.providers.watsonx.api_key:
                    logger.debug("Loaded WatsonX credentials from config")

                # Set Ollama endpoint
                if config.providers.ollama.endpoint:
                    os.environ["OLLAMA_BASE_URL"] = config.providers.ollama.endpoint
                    os.environ["OLLAMA_ENDPOINT"] = config.providers.ollama.endpoint
                    logger.debug("Loaded Ollama endpoint from config")

                # Set Azure credentials
                azure_creds = config.providers.credential_values("azure")
                if azure_creds.get("api_key"):
                    os.environ["AZURE_API_KEY"] = azure_creds["api_key"]
                if azure_creds.get("api_base"):
                    os.environ["AZURE_API_BASE"] = azure_creds["api_base"]
                if azure_creds.get("api_version"):
                    os.environ["AZURE_API_VERSION"] = azure_creds["api_version"]
                if azure_creds:
                    logger.debug("Loaded Azure OpenAI credentials from config")

                azure_ai_creds = config.providers.credential_values("azure_ai")
                if azure_ai_creds.get("api_key"):
                    os.environ["AZURE_AI_API_KEY"] = azure_ai_creds["api_key"]
                if azure_ai_creds.get("api_base"):
                    os.environ["AZURE_AI_API_BASE"] = azure_ai_creds["api_base"]
                if azure_ai_creds.get("api_version"):
                    os.environ["AZURE_AI_API_VERSION"] = azure_ai_creds["api_version"]
                if azure_ai_creds:
                    logger.debug("Loaded Azure AI Foundry credentials from config")

                # Determine model and provider for both probe and production client
                model_name = config.knowledge.embedding_model or OPENAI_DEFAULT_EMBEDDING_MODEL
                provider = config.knowledge.embedding_provider or "openai"
            except Exception as e:
                logger.debug("Could not load provider credentials from config", error=str(e))
                # Provide fallbacks if config loading failed
                model_name = OPENAI_DEFAULT_EMBEDDING_MODEL
                provider = "openai"
                # Ensure a dummy key is available to satisfy the AsyncOpenAI constructor
                # and avoid AuthenticationError if config loading failed.
                if not os.environ.get("OPENAI_API_KEY"):
                    os.environ["OPENAI_API_KEY"] = "no-key-required"
                    logger.debug("Using dummy OpenAI API key fallback (config load failed)")

            # API key for AsyncOpenAI constructor
            api_key = os.environ.get("OPENAI_API_KEY")

            async def probe_http2():
                """Returns True if HTTP/2 works, False to fall back to HTTP/1.1.

                Closes the probe client before returning so all connections are
                drained within the probe thread's event loop.  The actual
                production client is created after this thread exits, in the
                caller's event loop, avoiding cross-loop SSL transport errors.
                """
                # Use a standard OpenAI client for the probe (only runs for OpenAI provider)
                client = AsyncOpenAI(api_key=api_key)
                logger.info(f"Probing client with HTTP/2 using model {model_name}...")
                try:
                    await asyncio.wait_for(
                        client.embeddings.create(model=model_name, input=["test"]), timeout=5.0
                    )
                    logger.info(f"HTTP/2 probe successful with {model_name}")
                    return True
                except (TimeoutError, Exception) as probe_error:
                    logger.warning(
                        f"HTTP/2 probe failed with {model_name}, falling back to HTTP/1.1",
                        error=str(probe_error),
                    )
                    return False
                finally:
                    # Always close the probe client so its connections are fully
                    # torn down before the thread's event loop is closed.
                    try:
                        await client.close()
                    except Exception:
                        pass

            def run_probe_in_thread():
                """Run the async probe in a new thread with its own event loop"""
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    return loop.run_until_complete(probe_http2())
                finally:
                    loop.close()

            try:
                # Run the probe only for OpenAI provider; local and other providers
                # (Ollama, WatsonX) typically use HTTP/1.1 for reliability.
                if provider.lower() == "openai":
                    # Run the probe in a separate thread with its own event loop.
                    # Only the probe result (bool) crosses the thread boundary;
                    # the production client is created here so its connections are
                    # bound to the caller's event loop, not the (now closed) probe loop.
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                        future = executor.submit(run_probe_in_thread)
                        use_http2 = future.result(timeout=15)
                else:
                    use_http2 = False
                    logger.debug(f"Skipping HTTP/2 probe for provider: {provider}")

                if use_http2:
                    self._patched_async_client = patch_openai_with_mcp(AsyncOpenAI(api_key=api_key))
                    logger.info(
                        f"OpenAI-compatible client initialized with HTTP/2 (model: {model_name})"
                    )
                else:
                    http_client = httpx.AsyncClient(
                        http2=False, timeout=httpx.Timeout(60.0, connect=10.0)
                    )
                    self._patched_async_client = patch_openai_with_mcp(
                        AsyncOpenAI(api_key=api_key, http_client=http_client)
                    )
                    logger.info(
                        f"OpenAI-compatible client initialized with HTTP/1.1 fallback (model: {model_name})"
                    )
                logger.info("Successfully initialized OpenAI client")
            except Exception as e:
                logger.error(
                    f"Failed to initialize OpenAI client: {e.__class__.__name__}: {str(e)}"
                )
                raise ValueError(
                    f"Failed to initialize OpenAI client: {str(e)}. Please complete onboarding or set OPENAI_API_KEY environment variable."
                ) from e

            return self._patched_async_client

    @property
    def patched_llm_client(self):
        """Alias for patched_async_client - for backward compatibility with code expecting separate clients."""
        return self.patched_async_client

    async def refresh_patched_client(self):
        """Reset patched client so next use picks up updated provider credentials."""
        if self._patched_async_client is not None:
            try:
                await self._patched_async_client.close()
                logger.info("Closed patched client for refresh")
            except Exception as e:
                logger.warning("Failed to close patched client during refresh", error=str(e))
            finally:
                self._patched_async_client = None

    @property
    def docling_service(self):
        """Property that ensures DoclingService is initialized."""
        # Quick check without lock
        if self._docling_service is not None:
            return self._docling_service

        # Use lock to ensure only one thread initializes
        with self._client_init_lock:
            # Double-check after acquiring lock
            if self._docling_service is not None:
                return self._docling_service

            from services.docling_service import DoclingService

            self._docling_service = DoclingService(httpx_client=self.docling_http_client)
            return self._docling_service

    async def cleanup(self):
        """Cleanup resources - should be called on application shutdown"""
        # Close AsyncOpenAI client if it was created
        if self._patched_async_client is not None:
            try:
                await self._patched_async_client.close()
                logger.info("Closed AsyncOpenAI client")
            except Exception as e:
                logger.error("Failed to close AsyncOpenAI client", error=str(e))
            finally:
                self._patched_async_client = None

        # Close Langflow HTTP client if it exists
        if self.langflow_http_client is not None:
            try:
                await self.langflow_http_client.aclose()
                logger.info("Closed Langflow HTTP client")
            except Exception as e:
                logger.error("Failed to close Langflow HTTP client", error=str(e))
            finally:
                self.langflow_http_client = None

        # Close docling-serve HTTP client if it exists
        if self.docling_http_client is not None:
            try:
                await self.docling_http_client.aclose()
                logger.info("Closed docling-serve HTTP client")
            except Exception as e:
                logger.error("Failed to close docling-serve HTTP client", error=str(e))
            finally:
                self.docling_http_client = None

        # Close OpenSearch client if it exists
        if self.opensearch is not None:
            try:
                await self.opensearch.close()
                logger.info("Closed OpenSearch client")
            except Exception as e:
                logger.error("Failed to close OpenSearch client", error=str(e))
            finally:
                self.opensearch = None

        # Close Langflow client if it exists (also an AsyncOpenAI client)
        if self.langflow_client is not None:
            try:
                await self.langflow_client.close()
                logger.info("Closed Langflow client")
            except Exception as e:
                logger.error("Failed to close Langflow client", error=str(e))
            finally:
                self.langflow_client = None

    async def close(self):
        """Alias for cleanup() for convenience."""
        await self.cleanup()

    async def langflow_request(
        self,
        method: str,
        endpoint: str,
        *,
        idempotent: bool | None = None,
        **kwargs,
    ):
        """Central method for all Langflow API requests.

        Retries once with a fresh API key on auth failures (401/403), and retries
        transient failures according to whether the request is safe to repeat:

        - Any request is retried when it provably was not processed: connection
          errors before the request was sent, 429, and 503.
        - Only idempotent requests are also retried on 408/500/502/504 and on
          transport errors after sending (read timeouts, dropped connections).

        `idempotent` defaults to the method's RFC 9110 semantics (GET, HEAD,
        OPTIONS, PUT, DELETE). Pass `idempotent=True` for a POST/PATCH that sets
        absolute state and can be repeated harmlessly. Replaying a non-idempotent
        request such as `POST /api/v1/run/{flow}` re-executes the flow, and the
        replay's error hides the original failure.
        """
        is_idempotent = _is_idempotent_request(method, idempotent)
        retryable_statuses = _retryable_langflow_statuses(is_idempotent)
        max_attempts = max(1, LANGFLOW_REQUEST_RETRIES + 1)
        last_error: Exception | None = None
        auth_retry_attempted = False
        request_kwargs = dict(kwargs)
        passed_headers = request_kwargs.pop("headers", {}) or {}

        for attempt in range(max_attempts):
            api_key = await get_langflow_api_key()
            if not api_key:
                raise ValueError("No Langflow API key available")

            # Merge headers properly - passed headers take precedence over defaults
            default_headers = {"x-api-key": api_key, "Content-Type": "application/json"}
            headers = {**default_headers, **passed_headers}

            # HTTP headers must be ASCII; non-ASCII free-text globals (e.g. a
            # filename or owner name like こんにちは.pdf / José) would otherwise
            # raise UnicodeEncodeError in httpx. Percent-encode such values so
            # the request can be sent. ASCII values pass through unchanged.
            from utils.langflow_headers import ascii_safe_header_value

            headers = {
                k: ascii_safe_header_value(v) if isinstance(v, str) else v
                for k, v in headers.items()
            }

            # Remove Content-Type if explicitly set to None (for file uploads)
            if headers.get("Content-Type") is None:
                headers.pop("Content-Type", None)

            url = f"{LANGFLOW_URL}{endpoint}"

            client = self._ensure_langflow_http_client()

            try:
                response = await client.request(
                    method=method, url=url, headers=headers, **request_kwargs
                )
            except RuntimeError as exc:
                if "Event loop is closed" in str(exc) or "event loop" in str(exc).lower():
                    logger.warning(
                        "Langflow HTTP client event loop was closed, recreating client for active event loop",
                        endpoint=endpoint,
                    )
                    client = self._create_langflow_http_client()
                    response = await client.request(
                        method=method, url=url, headers=headers, **request_kwargs
                    )
                else:
                    raise
            except httpx.RequestError as exc:
                last_error = exc
                if attempt + 1 < max_attempts:
                    if not _is_retry_safe_transport_error(exc, is_idempotent):
                        logger.warning(
                            "Langflow request failed; not retrying non-idempotent request",
                            method=method,
                            endpoint=endpoint,
                            attempt=attempt + 1,
                            error_type=type(exc).__name__,
                            error=str(exc),
                        )
                        raise
                    delay = min(2**attempt, 4)
                    logger.warning(
                        "Langflow request transport error, retrying",
                        method=method,
                        endpoint=endpoint,
                        attempt=attempt + 1,
                        max_attempts=max_attempts,
                        error_type=type(exc).__name__,
                        error=str(exc),
                        retry_in_seconds=delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

            # Retry once with a fresh API key on auth failure
            if response.status_code in (401, 403) and not auth_retry_attempted:
                logger.warning(
                    "Langflow request auth failed, regenerating API key and retrying",
                    status_code=response.status_code,
                    endpoint=endpoint,
                )
                auth_retry_attempted = True
                api_key = await get_langflow_api_key(force_regenerate=True)
                if api_key:
                    headers["x-api-key"] = api_key
                    try:
                        client = self._ensure_langflow_http_client()
                        response = await client.request(
                            method=method, url=url, headers=headers, **request_kwargs
                        )
                    except RuntimeError as exc:
                        if "Event loop is closed" in str(exc) or "event loop" in str(exc).lower():
                            logger.warning(
                                "Langflow auth retry HTTP client event loop was closed, recreating client for active event loop",
                                endpoint=endpoint,
                            )
                            client = self._create_langflow_http_client()
                            response = await client.request(
                                method=method, url=url, headers=headers, **request_kwargs
                            )
                        else:
                            raise
                    except httpx.RequestError as exc:
                        last_error = exc
                        if attempt + 1 < max_attempts:
                            if not _is_retry_safe_transport_error(exc, is_idempotent):
                                logger.warning(
                                    "Langflow auth retry failed; not retrying "
                                    "non-idempotent request",
                                    method=method,
                                    endpoint=endpoint,
                                    attempt=attempt + 1,
                                    error_type=type(exc).__name__,
                                    error=str(exc),
                                )
                                raise
                            delay = min(2**attempt, 4)
                            logger.warning(
                                "Langflow auth retry transport error, retrying",
                                endpoint=endpoint,
                                attempt=attempt + 1,
                                max_attempts=max_attempts,
                                error=str(exc),
                                retry_in_seconds=delay,
                            )
                            await asyncio.sleep(delay)
                            continue
                        raise

            if response.status_code in (401, 403) and attempt + 1 < max_attempts:
                delay = min(2**attempt, 4)
                logger.warning(
                    "Langflow auth failure persists, retrying request",
                    endpoint=endpoint,
                    status_code=response.status_code,
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                    retry_in_seconds=delay,
                )
                await asyncio.sleep(delay)
                continue

            if (
                response.status_code in _LANGFLOW_IDEMPOTENT_ONLY_STATUSES
                and response.status_code not in retryable_statuses
                and attempt + 1 < max_attempts
            ):
                # Surface the first failure as-is: a replay would re-execute
                # the request (e.g. a whole flow run) and could mask the error.
                logger.warning(
                    "Langflow request failed; not retrying non-idempotent request",
                    method=method,
                    endpoint=endpoint,
                    status_code=response.status_code,
                    attempt=attempt + 1,
                )

            if response.status_code in retryable_statuses and attempt + 1 < max_attempts:
                delay = min(2**attempt, 4)
                logger.warning(
                    "Langflow request returned transient status, retrying",
                    method=method,
                    endpoint=endpoint,
                    status_code=response.status_code,
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                    retry_in_seconds=delay,
                )
                await asyncio.sleep(delay)
                continue

            return response

        if last_error is not None:
            raise last_error
        raise RuntimeError("Langflow request failed without a response")

    async def _create_langflow_global_variable(
        self,
        name: str,
        value: str,
        modify: bool = False,
        variable_type: str = "Credential",
    ):
        """Create a global variable in Langflow via API"""
        payload = {
            "name": name,
            "value": value,
            "default_fields": [],
            "type": variable_type,
        }

        try:
            response = await self.langflow_request("POST", "/api/v1/variables/", json=payload)

            if response.status_code in [200, 201]:
                logger.info(
                    "Successfully created Langflow global variable",
                    variable_name=name,
                )
            elif response.status_code == 400 and "already exists" in response.text:
                if modify:
                    logger.info(
                        "Langflow global variable already exists, attempting to update",
                        variable_name=name,
                    )
                    await self._update_langflow_global_variable(
                        name, value, variable_type=variable_type
                    )
                else:
                    logger.info(
                        "Langflow global variable already exists",
                        variable_name=name,
                    )
            else:
                logger.warning(
                    "Failed to create Langflow global variable",
                    variable_name=name,
                    status_code=response.status_code,
                )
        except Exception as e:
            logger.error(
                "Exception creating Langflow global variable",
                variable_name=name,
                error=str(e),
            )
            raise e

    async def _update_langflow_global_variable(
        self,
        name: str,
        value: str,
        variable_type: str = "Credential",
        target_variable: dict | None = None,
    ):
        """Update an existing global variable in Langflow via API"""
        try:
            if not target_variable:
                get_response = await self.langflow_request("GET", "/api/v1/variables/")

                if get_response.status_code != 200:
                    logger.error(
                        "Failed to retrieve variables for update",
                        variable_name=name,
                        status_code=get_response.status_code,
                    )
                    return

                variables = get_response.json()
                for variable in variables:
                    if variable.get("name") == name:
                        target_variable = variable
                        break

            if not target_variable:
                logger.error("Variable not found for update", variable_name=name)
                return

            variable_id = target_variable.get("id")
            if not variable_id:
                logger.error("Variable ID not found for update", variable_name=name)
                return

            current_type = target_variable.get("type")
            if current_type and current_type != variable_type:
                delete_response = await self.langflow_request(
                    "DELETE", f"/api/v1/variables/{variable_id}"
                )
                if delete_response.status_code not in [200, 204]:
                    logger.warning(
                        "Failed to delete Langflow global variable before type migration",
                        variable_name=name,
                        variable_id=variable_id,
                        current_type=current_type,
                        target_type=variable_type,
                        status_code=delete_response.status_code,
                        response_text=delete_response.text,
                    )
                    return

                recreate_payload = {
                    "name": name,
                    "value": value,
                    "default_fields": [],
                    "type": variable_type,
                }
                recreate_response = await self.langflow_request(
                    "POST", "/api/v1/variables/", json=recreate_payload
                )
                if recreate_response.status_code not in [200, 201]:
                    recreate_response = await self.langflow_request(
                        "POST", "/api/v1/variables/", json=recreate_payload
                    )
                if recreate_response.status_code in [200, 201]:
                    logger.info(
                        "Migrated Langflow global variable type",
                        variable_name=name,
                        variable_id=variable_id,
                        old_type=current_type,
                        new_type=variable_type,
                    )
                else:
                    raise RuntimeError(
                        f"Failed to recreate Langflow global variable '{name}' after type migration: "
                        f"status_code={recreate_response.status_code}, response={recreate_response.text}"
                    )
                return

            current_value = target_variable.get("value")
            current_default_fields = target_variable.get("default_fields", [])
            # Langflow redacts Credential values on GET (null) and treats an
            # empty stored value as "{name} variable not found." Always write
            # when the visible value is missing so placeholders can heal, and
            # rewrite whenever stale Apply To (default_fields) entries linger.
            if (
                current_value not in (None, "")
                and current_value == value
                and not current_default_fields
            ):
                logger.debug(
                    "Langflow global variable already up to date, skipping update",
                    variable_name=name,
                    variable_id=variable_id,
                )
                return

            # Update the variable using PATCH
            update_payload = {
                "id": variable_id,
                "name": name,
                "value": value,
                "default_fields": [],
                "type": variable_type,
            }

            patch_response = await self.langflow_request(
                "PATCH",
                f"/api/v1/variables/{variable_id}",
                json=update_payload,
                idempotent=True,
            )

            if patch_response.status_code == 200:
                logger.info(
                    "Successfully updated Langflow global variable",
                    variable_name=name,
                    variable_id=variable_id,
                )
            else:
                logger.warning(
                    "Failed to update Langflow global variable",
                    variable_name=name,
                    variable_id=variable_id,
                    status_code=patch_response.status_code,
                    response_text=patch_response.text,
                )

        except Exception as e:
            logger.error(
                "Exception updating Langflow global variable",
                variable_name=name,
                error=str(e),
            )

    def create_opensearch_client_from_jwt(self, jwt_token: str):
        """Create an OpenSearch client authenticated with a JWT bearer token.

        If jwt_token already contains an auth scheme (e.g. "Basic ..." or "Bearer ..."),
        it is used verbatim. Otherwise it is wrapped as a Bearer token.
        """
        headers = {}
        if isinstance(jwt_token, str) and jwt_token:
            if jwt_token.startswith(("Basic ", "Bearer ")):
                auth_header = jwt_token
            else:
                auth_header = f"Bearer {jwt_token}"
            headers["Authorization"] = auth_header

        return AsyncOpenSearch(
            hosts=[{"host": OPENSEARCH_HOST, "port": OPENSEARCH_PORT}],
            connection_class=AIOHttpConnection,
            scheme="https",
            use_ssl=True,
            verify_certs=OPENSEARCH_VERIFY_CERTS,
            ca_certs=OPENSEARCH_CA_CERTS,
            ssl_assert_hostname=OPENSEARCH_SSL_ASSERT_HOSTNAME,
            headers=headers,
            http_compress=True,
            timeout=30,  # 30 second timeout
            max_retries=3,
            retry_on_timeout=True,
            pool_maxsize=OPENSEARCH_POOL_MAXSIZE,
        )

    def create_basic_opensearch_client(self, username: str, password: str):
        """Create an OpenSearch client with explicit basic credentials."""
        return AsyncOpenSearch(
            hosts=[{"host": OPENSEARCH_HOST, "port": OPENSEARCH_PORT}],
            connection_class=AIOHttpConnection,
            scheme="https",
            use_ssl=True,
            verify_certs=OPENSEARCH_VERIFY_CERTS,
            ca_certs=OPENSEARCH_CA_CERTS,
            ssl_assert_hostname=OPENSEARCH_SSL_ASSERT_HOSTNAME,
            http_auth=(username, password),
            http_compress=True,
            timeout=30,
            max_retries=3,
            retry_on_timeout=True,
            pool_maxsize=OPENSEARCH_POOL_MAXSIZE,
        )

    def create_user_opensearch_client(self, jwt_token: str):
        """Create OpenSearch client with user's auth token."""
        return self.create_opensearch_client_from_jwt(jwt_token)

    def create_index_admin_opensearch_client(self, user_jwt_token: str = None):
        """Create the OpenSearch client used for index administration
        (init_index: index creation, mapping/settings updates), by run mode:

          saas/on_prem -> platform service token (JWT); required, raises if
                          unset. The end-user JWT (``user_jwt_token``, kept
                          for call-site compatibility but no longer consulted)
                          lacks index-admin privileges on managed OpenSearch,
                          so admin calls (e.g. HEAD /<index>) would fail.
          oss          -> OpenSearch basic auth

        Raises RuntimeError when saas/on_prem is missing OPENRAG_SERVICE_TOKEN.
        """
        from utils.run_mode_utils import get_run_mode, is_run_mode_on_prem, is_run_mode_saas

        if is_run_mode_saas() or is_run_mode_on_prem():
            service_token = get_openrag_service_token()
            if not service_token:
                raise RuntimeError(
                    "OPENRAG_SERVICE_TOKEN is required for the index-admin "
                    f"OpenSearch client in {get_run_mode()} mode."
                )
            logger.info(
                f"Index admin OpenSearch client: {get_run_mode()} mode, "
                "using platform service token"
            )
            return self.create_opensearch_client_from_jwt(service_token)
        # oss: build a fresh basic-auth client so credentials updated after
        # startup (e.g. during onboarding) take effect immediately.
        return self.create_basic_opensearch_client(
            get_opensearch_username(), get_opensearch_password()
        )


# Component template paths — derived from the centralized flows directory
def _component_path(env_var: str, filename: str) -> str:
    """Return a component path, using the env var override or the centralized flows dir."""
    env_val = os.getenv(env_var)
    if env_val:
        return env_val
    flows_dir = get_flows_path()
    return os.path.join(flows_dir, "components", filename)


WATSONX_LLM_COMPONENT_PATH = _component_path("WATSONX_LLM_COMPONENT_PATH", "watsonx_llm.json")
WATSONX_LLM_TEXT_COMPONENT_PATH = _component_path(
    "WATSONX_LLM_TEXT_COMPONENT_PATH", "watsonx_llm_text.json"
)
WATSONX_EMBEDDING_COMPONENT_PATH = _component_path(
    "WATSONX_EMBEDDING_COMPONENT_PATH", "watsonx_embedding.json"
)
OLLAMA_LLM_COMPONENT_PATH = _component_path("OLLAMA_LLM_COMPONENT_PATH", "ollama_llm.json")
OLLAMA_LLM_TEXT_COMPONENT_PATH = _component_path(
    "OLLAMA_LLM_TEXT_COMPONENT_PATH", "ollama_llm_text.json"
)
OLLAMA_EMBEDDING_COMPONENT_PATH = _component_path(
    "OLLAMA_EMBEDDING_COMPONENT_PATH", "ollama_embedding.json"
)

# Component IDs in flows

OPENAI_EMBEDDING_COMPONENT_DISPLAY_NAME = os.getenv(
    "OPENAI_EMBEDDING_COMPONENT_DISPLAY_NAME", "Embedding Model"
)
OPENAI_LLM_COMPONENT_DISPLAY_NAME = os.getenv("OPENAI_LLM_COMPONENT_DISPLAY_NAME", "Language Model")

AGENT_COMPONENT_DISPLAY_NAME = os.getenv("AGENT_COMPONENT_DISPLAY_NAME", "Agent")

# Provider-specific component IDs
WATSONX_EMBEDDING_COMPONENT_DISPLAY_NAME = os.getenv(
    "WATSONX_EMBEDDING_COMPONENT_DISPLAY_NAME", "IBM watsonx.ai Embeddings"
)
WATSONX_LLM_COMPONENT_DISPLAY_NAME = os.getenv(
    "WATSONX_LLM_COMPONENT_DISPLAY_NAME", "IBM watsonx.ai"
)

OLLAMA_EMBEDDING_COMPONENT_DISPLAY_NAME = os.getenv(
    "OLLAMA_EMBEDDING_COMPONENT_DISPLAY_NAME", "Ollama Embeddings"
)
OLLAMA_LLM_COMPONENT_DISPLAY_NAME = os.getenv("OLLAMA_LLM_COMPONENT_DISPLAY_NAME", "Ollama")

# Docling component ID for ingest flow
DOCLING_COMPONENT_DISPLAY_NAME = os.getenv("DOCLING_COMPONENT_DISPLAY_NAME", "Docling Serve")

LOCALHOST_URL = get_container_host() or "localhost"

# Global clients instance
clients = AppClients()


# Configuration access
def get_openrag_config():
    """Get current OpenRAG configuration."""
    return config_manager.get_config()


# Expose configuration settings for backward compatibility and easy access
def get_provider_config():
    """Get provider configuration."""
    return get_openrag_config().providers


def get_knowledge_config():
    """Get knowledge configuration."""
    return get_openrag_config().knowledge


def get_agent_config():
    """Get agent configuration."""
    return get_openrag_config().agent


def get_embedding_model() -> str:
    """Return the currently configured embedding model."""
    return get_openrag_config().knowledge.embedding_model or (
        OPENAI_DEFAULT_EMBEDDING_MODEL
        if get_openrag_config().knowledge.disable_ingest_with_langflow or is_langflow_disabled()
        else ""
    )


def get_index_name() -> str:
    """Return the currently configured index name."""
    return get_openrag_config().knowledge.index_name
