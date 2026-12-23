# Design: generic `/v1` connector sync and connection API

Status: proposed. Epic: [E] Generic connector sync and connections through the public v1 API and SDK (#122900). This doc is E1 (#122930); E2 (#122931), E3 (#122932), E4 (#122933) and E5 (#122934) implement it.

## Goal

Customers who run OpenRAG from scripts and schedulers (DigiOne first, on SharePoint on-prem) need to list their connectors, create a connection and start a sync without the UI. The internal routes already do this for every connector type under `/api/connectors/{type}/...`; this design exposes the same shape under `/v1`, the only supported customer surface.

One route shape serves every connector type. Differences between types are reported as data (`capabilities`), not as separate routes.

## Routes

| Method | Path | Purpose | Permission | Ticket |
|---|---|---|---|---|
| `GET` | `/v1/connectors` | Connector types available to the caller, their capabilities, and the caller's connections | `connectors:list:own` | E2 |
| `POST` | `/v1/connectors/{type}/sync` | Start a sync; returns task IDs | `connectors:use` | E2 |
| `POST` | `/v1/connectors/{type}/connections` | Create a connection from config and secrets | `connectors:create` | E5 |
| `PATCH` | `/v1/connectors/{type}/connections/{connection_id}` | Update a connection's config, secrets or name | `connectors:create` | E5 |
| `POST` | `/v1/connectors/{type}/connections/test` | Check config and secrets against the source without saving | `connectors:create` | E5 |

Permissions are the ones the matching internal routes use. The internal list route has no permission gate; `/v1` uses `connectors:list:own`, which every role that can sync already holds.

### Auth

No change. The routes use the existing `/v1` dependency (`require_api_key_permission`), so they accept an API key (`X-API-Key`) and the gateway-forwarded JWT in CPD, exactly like `/v1/documents/ingest`. RBAC and the workspace connector-access policy apply as on the internal routes: a connector type blocked by policy returns `403`.

## `GET /v1/connectors`

```json
{
  "connectors": [
    {
      "type": "sharepoint_onprem",
      "name": "SharePoint (on-prem)",
      "kind": "bucket",
      "available": true,
      "capabilities": {
        "sync_scopes": ["indexed", "files"],
        "sync_modes": ["full"],
        "connection_api": true
      },
      "connections": [
        {
          "connection_id": "6f1c...",
          "name": "Intranet",
          "is_active": true,
          "created_at": "2026-12-01T10:00:00Z",
          "last_sync": null
        }
      ]
    }
  ]
}
```

- Connections are the caller's own. Config and secrets are never returned here.
- Listing does not contact the source: it does not authenticate each connection, so it stays fast for schedulers. A connection that can no longer sign in fails the sync with `404 No working ... connections found`, as internally.
- `capabilities` is computed per type, never hard-coded per route:
  - `sync_scopes`: which scope fields `POST .../sync` accepts for this type (see below).
  - `sync_modes`: `["full"]` today. `delta` is added per type when C1/C3 land.
  - `connection_api`: whether connections can be created through `/v1` (E5). True for plugin connectors (config-and-secret forms, e.g. SharePoint on-prem). False for OAuth connectors, which need a browser consent step.

## `POST /v1/connectors/{type}/sync`

### Request

```json
{
  "connection_id": "6f1c...",
  "selected_files": ["<file id>", "..."],
  "bucket_filter": ["<bucket>"],
  "sync_all": false,
  "max_files": 500,
  "replace_duplicates": false,
  "filter_ids": ["<knowledge filter id>"]
}
```

All fields are optional. Unknown fields are rejected with `400`, so a client never believes a provisional option (below) took effect.

| Field | Meaning | Scope name in `capabilities.sync_scopes` |
|---|---|---|
| none of the scope fields | Re-sync the files already indexed from this connector type: changed files are re-ingested and files deleted at the source are removed (orphan reconcile). | `indexed` |
| `selected_files` | Ingest these source file IDs. Folders expand to their files where the connector supports it. | `files` |
| `bucket_filter` | Ingest new and changed files from these buckets or containers. | `buckets` |
| `sync_all` | Ingest everything the connection can see. | `all` |
| `connection_id` | The connection to use. Required for a plugin connector when `selected_files` is set. When omitted, the first active connection that authenticates is used. When given, it is authoritative: an unknown or inactive ID is `404`, never a fallback. | |
| `max_files` | Cap on files in this sync. A capped re-sync skips orphan reconcile, so a partial listing never deletes documents. | |
| `replace_duplicates` | Replace indexed files with the same name instead of skipping them. | |
| `filter_ids` | Saved knowledge filters every synced document joins when its task completes. Same checks as `/v1/documents/ingest` (D1a). | |

A scope the type does not support returns `400`. Today plugin connectors support `indexed` and `files` (with `connection_id`); built-in bucket connectors add `buckets` and `all`; OAuth connectors add `all`. Managed connectors (the website crawler) have their own routes and report no sync scopes.

### Response

`202 Accepted`:

```json
{ "status": "sync_started", "task_ids": ["<task id>"] }
```

Progress is read through `GET /v1/tasks/{task_id}` and `GET /v1/tasks/{task_id}/enhanced`.

A sync is usually one task. A bucket sync can start two (new files and changed files, because replacement is decided per task), so the response is a list. When the bulk-ingestion engine (B1/B2) introduces a parent task, the response gains `task_id` (the parent) next to `task_ids`; clients that read `task_ids` keep working.

When there is nothing to do, the response is `200` with `{"status": "no_files", "message": "..."}` and no task.

With `filter_ids`, already-indexed documents that are not re-ingested (unchanged files, duplicates that are skipped) join the filters before the response. Only the caller's own chunks are labeled, using the same owner rule as `PATCH /filters/{id}/documents`. Indexed documents the caller doesn't own (shared, or another user's copy) are left out and counted in `filters_skipped` on the `202` or `200` body. A `200` that labeled at least one document also carries `"filters_applied": true` and `filter_ids`. A label write that fails on an owned document is a `500` and starts no task; retrying is safe.

### Errors

| Code | When |
|---|---|
| `400` | Unknown body field; scope not supported by this type; `filter_ids` with filter collections disabled, or naming a filter that has other conditions (`scoped_by`) |
| `401` | Missing or invalid credentials |
| `403` | Missing `connectors:use`; connector type blocked by workspace policy; caller can't edit a filter in `filter_ids` |
| `404` | No active connection of this type; unknown `connection_id`; no connection that authenticates; unknown filter in `filter_ids` |

### Provisional fields (not accepted yet)

These are part of the contract and reserved, but rejected with `400` until the ticket that implements them lands:

| Field | Values | Lands with |
|---|---|---|
| `mode` | `full` (default) \| `delta` | C1 (delta mechanism), C3 (on-prem delta), C4 (full sync) |
| `reconcile_deletions` | bool, default true for `indexed` | A3 (#122903): today reconcile runs on every uncapped `indexed` sync |
| `page_size` | int | B2 (#122911): one task per page |
| `scope.sites`, `scope.libraries` | lists | B4: whole-library scope for SharePoint on-prem |
| `metadata` | object | D1c (#122925): labels through v1 sync |

When one lands, its type's `capabilities` reports it (for example `"sync_modes": ["full", "delta"]`), so clients can feature-detect instead of version-checking.

## Connections (E5)

```json
POST /v1/connectors/sharepoint_onprem/connections
{ "name": "Intranet", "config": { "<field>": "...", "<secret field>": "..." } }

201 { "connection_id": "6f1c...", "status": "connected" }
```

- `config` holds the type's fields, secrets included; the field list is the type's `config_fields` (the same descriptors the UI form renders).
- Validation is the UI's Test/Save path (`plugin_test` / `plugin_configure`): unknown or missing fields `422`, failed sign-in `400` with a client-safe reason, encryption key missing `503`.
- One connection per type and user, as in the UI: a second `POST` returns `409` with the existing `connection_id`; change it with `PATCH`. A `connection_id` in the `POST` body is `400`.
- `PATCH .../connections/{id}` takes the same body; omitted or empty secret fields keep their stored value, and a credential pair (such as username and password) must change together (`422` otherwise). Changing the server URL needs the credentials again (`422` otherwise), so stored secrets are never sent to a new host. Another user's connection is `404`.
- `POST .../connections/test` validates and signs in without saving; with a `connection_id`, the stored values fill the fields the body leaves out, except secrets when the server URL differs (`422`).
- `GET /v1/connectors` lists `config_fields` for types with `connection_api: true`, so a client can build the `config` without the UI.
- Secrets are write-only: no response, list or error includes them.
- Only types with `capabilities.connection_api: true` accept these routes; others return `404`.
- Scope (decided with product): plugin connectors first, SharePoint on-prem being the first consumer. OAuth connectors stay UI-created.

## SDK (E3)

Python shown; TypeScript mirrors it in camelCase (`filterIds`, `connectionId`).

```python
connectors = await client.connectors.list()
result = await client.connectors.sync(
    "sharepoint_onprem", connection_id=cid, selected_files=[...], filter_ids=[fid]
)
statuses = await client.connectors.wait(result)          # waits on every task
conn = await client.connectors.create_connection("sharepoint_onprem", config={...}, name="Intranet")
await client.connectors.test_connection("sharepoint_onprem", config={...})
await client.connectors.update_connection("sharepoint_onprem", conn.connection_id, config={...})
```

## How the tickets map onto this contract

| Ticket | Field or behaviour |
|---|---|
| C3 #122917, C4 #122918 (full and incremental sync) | `mode`; `capabilities.sync_modes` |
| A3 #122903 (deleted-document removal) | `reconcile_deletions`; today implied by the `indexed` scope |
| B1 #122910 (background sync, task ID) | `task_ids` now; parent `task_id` added |
| B2 #122911 (sync in smaller tasks) | `page_size`; child tasks under the parent |
| D1a #122923, D1c #122925 (labels at ingest and search) | `filter_ids` now; `metadata` later |
| B4 (whole-library scope) | `scope.sites`, `scope.libraries` |

## Coverage of the three reference connectors

| Connector | Type | Create connection | Sync |
|---|---|---|---|
| SharePoint on-prem | plugin, `bucket` kind | `/v1` (E5) | `files` with `connection_id`, or `indexed` |
| SharePoint Online | `sharepoint`, `oauth` | UI (OAuth consent) | `indexed`, `files`, `all` |
| Amazon S3 | `aws_s3`, `bucket` | UI | `indexed`, `files`, `buckets`, `all` |

## Out of scope

Implementation (E2, E3, E5), webhooks (on-prem sources behind a VPN cannot reach OpenRAG; schedule the sync instead), deleting connections through `/v1`, and the internal `/api` routes, which keep their current contract.
