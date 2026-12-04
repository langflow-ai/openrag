"""Internal v0 route registrations.

All endpoints not under /v1/* and not the MCP mount.

Auth and service injection are handled inside each handler via FastAPI
Depends, not here. This module only wires URL → handler.
"""

from fastapi import FastAPI, status

from api import (
    auth,
    chat,
    connectors,
    docling,
    documents,
    files,
    flows,
    ingest_preview,
    knowledge_filter,
    langflow_files,
    langflow_ingest,
    models,
    nudges,
    oidc,
    plugin_connectors,
    provider_health,
    router,
    search,
    settings,
    tasks,
    upload,
)
from api import keys as api_keys
from api.health import (
    diagnose_console_component,
    get_console_component_logs,
    get_console_status,
    health_check,
    opensearch_health_ready,
    sync_console_component,
)
from api.schemas.tasks import ErrorResponse, TaskRetryResponse
from connectors.registry import get_route_connector_classes
from utils.run_mode_utils import is_run_mode_oss


def register_internal_routes(app: FastAPI):
    # Langflow Files endpoints
    app.add_api_route(
        "/langflow/files/upload",
        langflow_files.upload_user_file,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/langflow/ingest",
        langflow_files.run_ingestion,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/langflow/files",
        langflow_files.delete_user_files,
        methods=["DELETE"],
        tags=["internal"],
    )
    app.add_api_route(
        "/langflow/upload_ingest",
        langflow_files.upload_and_ingest_user_file,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/internal/ingest/chunks",
        langflow_ingest.ingest_langflow_chunks,
        methods=["POST"],
        tags=["internal"],
    )

    # Upload endpoints
    app.add_api_route("/upload_context", upload.upload_context, methods=["POST"], tags=["internal"])
    app.add_api_route("/upload_path", upload.upload_path, methods=["POST"], tags=["internal"])
    app.add_api_route("/upload_options", upload.upload_options, methods=["GET"], tags=["internal"])
    app.add_api_route("/upload_bucket", upload.upload_bucket, methods=["POST"], tags=["internal"])

    # Ingest preview endpoints (Docling layout + index proof for preview-mode ingests)
    app.add_api_route(
        "/ingest/preview/{task_id}/docling",
        ingest_preview.get_parse_preview,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/ingest/preview/{task_id}/index-proof",
        ingest_preview.get_index_proof,
        methods=["GET"],
        tags=["internal"],
    )

    # Task endpoints
    # Literal sub-paths must be registered before the parameterised /{task_id}
    # so Starlette does not absorb "enhanced" as a task_id value.
    app.add_api_route(
        "/tasks/enhanced", tasks.all_tasks_enhanced, methods=["GET"], tags=["internal"]
    )
    app.add_api_route("/tasks/{task_id}", tasks.task_status, methods=["GET"], tags=["internal"])
    app.add_api_route(
        "/tasks/{task_id}/enhanced",
        tasks.task_status_enhanced,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route("/tasks", tasks.all_tasks, methods=["GET"], tags=["internal"])
    app.add_api_route(
        "/tasks/{task_id}/retry",
        tasks.retry_task,
        methods=["POST"],
        tags=["internal"],
        status_code=status.HTTP_202_ACCEPTED,
        response_model=TaskRetryResponse,
        responses={
            400: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            500: {"model": ErrorResponse},
        },
    )
    app.add_api_route(
        "/tasks/{task_id}/cancel",
        tasks.cancel_task,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/tasks/{task_id}",
        tasks.delete_task,
        methods=["DELETE"],
        tags=["internal"],
        responses={
            200: {"model": tasks._DeletedTaskResponse},
            404: {"model": tasks._TaskNotFoundResponse},
            409: {"model": tasks._TaskInProgressResponse},
        },
    )
    app.add_api_route(
        "/tasks",
        tasks.delete_all_terminal_tasks,
        methods=["DELETE"],
        tags=["internal"],
    )
    app.add_api_route(
        "/tasks/{task_id}/files/cancel",
        tasks.cancel_file,
        methods=["POST"],
        tags=["internal"],
    )

    # Search endpoint
    app.add_api_route("/search", search.search, methods=["POST"], tags=["internal"])
    app.add_api_route("/search/suggest", search.suggest, methods=["POST"], tags=["internal"])

    # File listing/search endpoints
    app.add_api_route("/files", files.list_files, methods=["GET"], tags=["internal"])
    app.add_api_route("/files/search", files.search_files, methods=["GET"], tags=["internal"])
    app.add_api_route(
        "/files/upload-histogram", files.upload_histogram, methods=["GET"], tags=["internal"]
    )

    # Knowledge Filter endpoints
    app.add_api_route(
        "/knowledge-filter",
        knowledge_filter.create_knowledge_filter,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/knowledge-filter/search",
        knowledge_filter.search_knowledge_filters,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/knowledge-filter/{filter_id}",
        knowledge_filter.get_knowledge_filter,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/knowledge-filter/{filter_id}",
        knowledge_filter.update_knowledge_filter,
        methods=["PUT"],
        tags=["internal"],
    )
    app.add_api_route(
        "/knowledge-filter/{filter_id}",
        knowledge_filter.delete_knowledge_filter,
        methods=["DELETE"],
        tags=["internal"],
    )

    # Knowledge Filter Subscription endpoints
    app.add_api_route(
        "/knowledge-filter/{filter_id}/subscribe",
        knowledge_filter.subscribe_to_knowledge_filter,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/knowledge-filter/{filter_id}/subscriptions",
        knowledge_filter.list_knowledge_filter_subscriptions,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/knowledge-filter/{filter_id}/subscribe/{subscription_id}",
        knowledge_filter.cancel_knowledge_filter_subscription,
        methods=["DELETE"],
        tags=["internal"],
    )

    # Knowledge Filter Webhook endpoint (no auth required - called by OpenSearch)
    app.add_api_route(
        "/knowledge-filter/{filter_id}/webhook/{subscription_id}",
        knowledge_filter.knowledge_filter_webhook,
        methods=["POST"],
        tags=["internal"],
    )

    # Chat endpoints
    app.add_api_route("/chat", chat.chat_endpoint, methods=["POST"], tags=["internal"])
    app.add_api_route("/langflow", chat.langflow_endpoint, methods=["POST"], tags=["internal"])

    # Chat history endpoints
    app.add_api_route(
        "/chat/history", chat.chat_history_endpoint, methods=["GET"], tags=["internal"]
    )
    app.add_api_route(
        "/langflow/history",
        chat.langflow_history_endpoint,
        methods=["GET"],
        tags=["internal"],
    )

    # Session deletion endpoints
    app.add_api_route(
        "/sessions/{session_id}",
        chat.delete_session_endpoint,
        methods=["DELETE"],
        tags=["internal"],
    )
    app.add_api_route(
        "/sessions",
        chat.bulk_delete_sessions_endpoint,
        methods=["DELETE"],
        tags=["internal"],
    )

    # Authentication endpoints
    app.add_api_route("/auth/init", auth.auth_init, methods=["POST"], tags=["internal"])
    app.add_api_route("/auth/callback", auth.auth_callback, methods=["POST"], tags=["internal"])
    app.add_api_route("/auth/me", auth.auth_me, methods=["GET"], tags=["internal"])
    app.add_api_route("/auth/logout", auth.auth_logout, methods=["POST"], tags=["internal"])
    app.add_api_route("/auth/ibm/login", auth.ibm_login, methods=["POST"], tags=["internal"])

    # Connector endpoints
    app.add_api_route("/connectors", connectors.list_connectors, methods=["GET"], tags=["internal"])
    app.add_api_route(
        "/connectors/workspace-policy",
        connectors.get_connector_workspace_policy,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/user-access",
        connectors.get_connector_user_access,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/user-access",
        connectors.update_connector_user_access,
        methods=["PUT"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/oauth-config",
        connectors.get_connector_oauth_config,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/oauth-config/{credential_key}",
        connectors.update_connector_oauth_config,
        methods=["PUT"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/oauth-config/{credential_key}",
        connectors.delete_connector_oauth_config,
        methods=["DELETE"],
        tags=["internal"],
    )
    # Built-ins and enhancements can register provider-specific routes. Customer
    # plugins only use the host's validated generic routes below.
    for cls in get_route_connector_classes():
        cls.register_routes(app)
    app.add_api_route(
        "/connectors/{connector_type}/plugin-defaults",
        plugin_connectors.plugin_defaults,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/plugin-test",
        plugin_connectors.plugin_test,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/plugin-configure",
        plugin_connectors.plugin_configure,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/{connection_id}/picker/children",
        plugin_connectors.plugin_picker_children,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/sync",
        connectors.connector_sync,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/check-duplicates",
        connectors.connector_check_duplicates,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/sync-preview",
        connectors.connector_sync_preview,
        methods=["POST"],
        tags=["internal"],
    )
    # Failed-ingestion registry (list / retry). Static paths, so they must not be
    # swallowed by a /connectors/{connector_type}/... route registered after them.
    app.add_api_route(
        "/connectors/failed-ingestions",
        connectors.list_failed_ingestions,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/failed-ingestions/clear",
        connectors.clear_failed_ingestions,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/sync-all",
        connectors.sync_all_connectors,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/sync-all-preview",
        connectors.connectors_sync_all_preview,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/status",
        connectors.connector_status,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/token",
        connectors.connector_token,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/disconnect",
        connectors.connector_disconnect,
        methods=["DELETE"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/webhook",
        connectors.connector_webhook,
        methods=["POST", "GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/connectors/{connector_type}/{connection_id}/browse",
        connectors.browse_connection_files,
        methods=["GET"],
        tags=["internal"],
    )

    # Document endpoints
    app.add_api_route(
        "/documents/check-filename",
        documents.check_filename_exists,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/documents/delete-by-filename",
        documents.delete_documents_by_filename,
        methods=["POST"],
        tags=["internal"],
    )

    # OIDC endpoints
    app.add_api_route(
        "/.well-known/openid-configuration",
        oidc.oidc_discovery,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route("/auth/jwks", oidc.jwks_endpoint, methods=["GET"], tags=["internal"])
    app.add_api_route(
        "/auth/introspect",
        oidc.token_introspection,
        methods=["POST"],
        tags=["internal"],
    )

    # Settings endpoints
    app.add_api_route("/settings", settings.get_settings, methods=["GET"], tags=["internal"])
    app.add_api_route(
        "/settings", settings.update_settings_endpoint, methods=["POST"], tags=["internal"]
    )
    app.add_api_route(
        "/onboarding/state",
        settings.update_onboarding_state,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/openrag-docs/refresh",
        settings.refresh_openrag_docs,
        methods=["POST"],
        tags=["internal"],
    )

    # Provider health check endpoint
    app.add_api_route(
        "/provider/health",
        provider_health.check_provider_health,
        methods=["GET"],
        tags=["internal"],
    )

    # Health check endpoints
    app.add_api_route("/health", health_check, methods=["GET"], tags=["internal"])
    app.add_api_route("/search/health", opensearch_health_ready, methods=["GET"], tags=["internal"])

    # Console status endpoint (browser session auth — mirrors /v1/status for the UI).
    # OSS-only: not registered in saas or on_prem deployments.
    if is_run_mode_oss():
        app.add_api_route("/status", get_console_status, methods=["GET"], tags=["internal"])

        # Console status endpoints (browser session auth — mirrors /v1/status* for the UI)
        # The specific /logs sub-route must be registered before the bare /status route.
        app.add_api_route(
            "/status/{component}/logs",
            get_console_component_logs,
            methods=["GET"],
            tags=["internal"],
        )
        # Per-component actions (#2183): sync re-checks, diagnose explains failures.
        app.add_api_route(
            "/status/{component}/sync",
            sync_console_component,
            methods=["POST"],
            tags=["internal"],
        )
        app.add_api_route(
            "/status/{component}/diagnose",
            diagnose_console_component,
            methods=["GET"],
            tags=["internal"],
        )

    # Models endpoints
    app.add_api_route(
        "/models/openai", models.get_openai_models, methods=["POST"], tags=["internal"]
    )
    app.add_api_route(
        "/models/anthropic",
        models.get_anthropic_models,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/models/ollama", models.get_ollama_models, methods=["GET"], tags=["internal"]
    )
    app.add_api_route("/models/ibm", models.get_ibm_models, methods=["POST"], tags=["internal"])
    app.add_api_route(
        "/models/watsonx_onprem/spaces",
        models.get_watsonx_onprem_spaces,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/models/{provider}/discover",
        models.discover_provider_models,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/models/catalog", models.get_model_catalog, methods=["GET"], tags=["internal"]
    )
    app.add_api_route(
        "/models/providers", models.get_model_providers, methods=["GET"], tags=["internal"]
    )

    # Onboarding endpoints
    app.add_api_route("/onboarding", settings.onboarding, methods=["POST"], tags=["internal"])
    app.add_api_route(
        "/onboarding/rollback",
        settings.rollback_onboarding,
        methods=["POST"],
        tags=["internal"],
    )

    # Docling preset update endpoint
    app.add_api_route(
        "/settings/docling-preset",
        settings.update_docling_preset,
        methods=["PATCH"],
        tags=["internal"],
    )

    # Nudges endpoints
    app.add_api_route(
        "/nudges", nudges.nudges_from_kb_endpoint, methods=["POST"], tags=["internal"]
    )
    app.add_api_route(
        "/nudges/{chat_id}",
        nudges.nudges_from_chat_id_endpoint,
        methods=["POST"],
        tags=["internal"],
    )

    # Flow reset endpoint
    app.add_api_route(
        "/reset-flow/{flow_type}",
        flows.reset_flow_endpoint,
        methods=["POST"],
        tags=["internal"],
    )

    # Flow updates endpoints
    app.add_api_route(
        "/settings/flows/updates-available",
        flows.get_flows_updates_endpoint,
        methods=["GET"],
        tags=["internal"],
    )
    app.add_api_route(
        "/settings/flows/update",
        flows.bulk_update_flows_endpoint,
        methods=["POST"],
        tags=["internal"],
    )
    app.add_api_route(
        "/settings/flows/dismiss-update",
        flows.dismiss_flows_update_endpoint,
        methods=["POST"],
        tags=["internal"],
    )

    # Router upload ingest endpoint
    app.add_api_route(
        "/router/upload_ingest",
        router.upload_ingest_router,
        methods=["POST"],
        tags=["internal"],
    )

    # Docling service proxy
    app.add_api_route("/docling/health", docling.health, methods=["GET"], tags=["internal"])

    # ===== Users Endpoints (JWT auth) =====
    from api import config as config_api
    from api import users as users_api

    app.include_router(users_api.router)
    # Public — must work pre-auth so the onboarding wizard can render.
    app.include_router(config_api.router)

    # ===== API Key Management Endpoints (JWT auth for UI) =====
    app.add_api_route("/keys", api_keys.list_keys_endpoint, methods=["GET"], tags=["internal"])
    app.add_api_route("/keys", api_keys.create_key_endpoint, methods=["POST"], tags=["internal"])
    app.add_api_route(
        "/keys/{key_id}",
        api_keys.revoke_key_endpoint,
        methods=["DELETE"],
        tags=["internal"],
    )
