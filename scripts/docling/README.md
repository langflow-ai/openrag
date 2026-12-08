# docling-serve API check

OpenRAG calls five docling-serve endpoints. `check_docling_api.sh` calls each one
the way the backend does and prints a verdict and a sample response per step.
It then checks that the returned `DoclingDocument` has the fields OpenRAG reads
and a schema version Langflow can load. Use it to confirm a docling-serve
instance works before pointing OpenRAG at it.

The client code is `src/services/docling_service.py`. The health proxy is
`src/api/docling.py` and the status checks are in `src/services/status_checks.py`.

## Run the check

Requires `curl` and `jq`.

```bash
# local docling-serve, bundled sample PDF
scripts/docling/check_docling_api.sh

# remote instance with auth and your own file
scripts/docling/check_docling_api.sh \
  -u https://docling.example.com \
  -a "$JWT" \
  -f ./contract.pdf \
  -o /tmp/docling-result.json

# CPD: compare the emitted schema with the docling-core in the Langflow pod
oc port-forward -n cpd-instance deploy/docling-serve 5004:5002
scripts/docling/check_docling_api.sh -u http://localhost:5004 \
  --consumer-exec "oc -n cpd-instance exec deploy/openrag-lf -c langflow --"

# offline tests of the schema rules
scripts/docling/check_docling_api.sh --self-test
```

| Option | Default | Meaning |
|---|---|---|
| `-u, --url` | `$DOCLING_SERVE_URL`, else `http://localhost:5001` | docling-serve base URL |
| `-a, --auth` | `$DOCLING_AUTH` | `Authorization` value; a bare token gets `Bearer ` prepended |
| `-f, --file` | `scripts/docling/data/sample.pdf` (1 page, text layer) | document to convert |
| `--ocr` | off | send `do_ocr=true` (needed for scanned PDFs) |
| `--no-tables` | tables on | send `do_table_structure=false` |
| `--preview` | off | use OpenRAG's preview-mode options |
| `-t, --timeout` | `300` | seconds to wait for the conversion |
| `-o, --out` | none | save the full `/v1/result` JSON |
| `-k, --insecure` | off | skip TLS verification |
| `--max-schema` | `$DOCLING_MAX_SCHEMA`, else `LF_SCHEMA_DEFAULT` in the script | highest `DoclingDocument` schema the consumer accepts, e.g. `1.10.0` |
| `--consumer-exec` | none | command prefix that runs `python` where Langflow lives; the script reads its docling-core schema version and uses it instead of `--max-schema` |
| `--self-test` | off | run the schema compatibility tests offline and exit |

The script exits `0` and prints `COMPATIBLE` when every check passes. If any
check fails it exits `1` and prints `NOT COMPATIBLE: do not upgrade to this
docling-serve`, with the docling-serve, docling-core and schema versions. Every
failure prints a hint for its HTTP status. When conversion succeeds it summarises
`document.json_content`: page, text, table and picture counts, plus the first
five text items.

## CI compatibility check

The `Docling API compatibility` job in `.github/workflows/test-ci.yml` catches
upgrades where docling-serve converts a document successfully but Langflow
cannot load the result (the 1.12.0 vs 1.10.0 schema incident). It runs
`scripts/docling/run_compat_check.sh`, which:

1. reads `docling-core` and `CURRENT_VERSION` from the OpenRAG Langflow image
   (the PR's own image: GHCR for ordinary PRs, the image artifact for fork PRs);
2. starts docling-serve with `scripts/docling_ctl.py`, so it uses the pins in
   `src/tui/managers/docling_manager.py` (no second list of pins);
3. runs `check_docling_api.sh` on `data/sample.pdf` (OCR and picture
   descriptions off) with `--max-schema` set to the consumer's schema and
   `--expect-text DOCLING-CHECK-001`, saving the full result;
4. runs `validate_docling_result.py` in a short-lived container from the
   Langflow image (entrypoint overridden, no Langflow server). It rejects
   failure/error payloads and missing document data, then calls
   `DoclingDocument.model_validate(result["document"]["json_content"])`.

The full OpenRAG stack is not started. Passing means the pinned docling-serve
output for this one PDF and these options is loadable by this Langflow image.
It says nothing about OCR, preview, VLM or other formats.

### Reproduce locally

Prerequisites: `uv`, `docker`, `jq`, `curl`, network access (the first run
downloads docling and models), and an available `DOCLING_PORT` (default 5001).
An existing Docling service can keep running on a different port.

```bash
# use a locally built or pulled Langflow image
docker build -f Dockerfile.langflow -t langflowai/openrag-langflow:local .
LANGFLOW_IMAGE=langflowai/openrag-langflow:local scripts/docling/run_compat_check.sh
# optional: DOCLING_PORT, DOCLING_START_TIMEOUT (600), DOCLING_READY_TIMEOUT (30),
#           DOCLING_CONVERT_TIMEOUT (300), output dir as $1
# DOCLING_READY_TIMEOUT is an extra grace period after the launcher's own startup wait.
# The launcher exits 0 while the child process is alive even if its port wait expired,
# so the runner then polls GET /health (HTTP 200 only) for up to that many seconds.
# In CI the worst case is 900 + 30 + 300 s, inside the 25-minute step.

# offline tests
uv run python -m unittest discover -s scripts/docling -p test_process_ownership.py -v
scripts/docling/check_docling_api.sh --self-test
docker run --rm --entrypoint python -v "$PWD/scripts/docling:/check:ro" -w /check \
  langflowai/openrag-langflow:local -B -m unittest test_validate_docling_result -v
```

Exit codes: `0` compatible; `1` any failure (consumer discovery, startup,
readiness, request, conversion, timeout, expected text, validation); `2` invalid
configuration (`DOCLING_READY_TIMEOUT`), reported before anything starts. SIGINT and SIGTERM
exit with 130 and 143, respectively, and use the same cleanup path.

Each invocation creates a fresh `.docling-state.*` directory inside its output
directory and passes it to `docling_ctl.py --state-dir` for both start and stop.
This private directory contains its own PID identity and service log; the
user's `~/.openrag/tui/.docling.pid` and log are never adopted or overwritten.
Cleanup checks both PID and process creation time before signaling, so a reused
PID cannot authorize stopping a replacement process. Ownership is recorded
before waiting for startup, allowing failed or interrupted starts to be cleaned
up too. Repeated cleanup is harmless. Concurrent invocations need distinct
available ports; each stops only its own process. SIGKILL cannot run cleanup.

Diagnostics are written to `docling-compat-out/` (CI artifact
`docling-compat-diagnostics`): `consumer-version.txt`, `consumer-discovery.err`,
`start.log`, `docling-serve.log`, `checker.log`, `result.json`,
`validation.log`, `stop.log`.

Common failures:

| Symptom | Cause |
|---|---|
| `producer schema 1.12.0 ... consumer ... schema 1.10.0` | docling/docling-core pins in `docling_manager.py` emit a newer schema than the Langflow image's docling-core. Fix the pins or the image in a separate change |
| `could not read docling-core from IMAGE` | wrong image name/tag or no docling-core in the image |
| start timeout or `docling-serve failed to start` | package resolution or download failure; read `start.log` and `docling-serve.log` |
| `docling-serve did not become ready within Ns after launcher startup` | startup/readiness failure, not an incompatibility: the process is alive but `/health` never returned HTTP 200. The checker and validation are skipped and `NOT COMPATIBLE` is not printed. Read `start.log` and `docling-serve.log`; raise `DOCLING_START_TIMEOUT` or `DOCLING_READY_TIMEOUT` on slow first runs |
| `invalid DOCLING_READY_TIMEOUT` (exit 2) | the value must be a whole number of seconds, 1-9999 |
| `expected text ... not found` | conversion succeeded but extraction is broken |
| port already in use | choose an available `DOCLING_PORT`; the check never reuses someone else's instance |
| `Cannot verify owned Docling process` | process identity is missing, malformed or changed; cleanup refuses to signal an unverified process |

### Automated upgrade PRs

`upstream-version-prs.yml` edits `docling_manager.py`, `Dockerfile.langflow`,
etc., all of which trigger this job. Pull requests created with the default
`GITHUB_TOKEN` do not trigger workflows, so this check only runs on those PRs
when the `UPSTREAM_UPDATE_TOKEN` secret (a PAT or app token) is configured.
Otherwise push an empty commit or close and reopen the PR to start CI.

## Schema check

Step 6 checks the result against the schema the OpenRAG backend expects (shape, below).
Step 7 checks that Langflow can load the emitted `DoclingDocument` (version, below).

**Shape.** For the backend, `document.json_content` must exist with a `texts`
array, a `pages` object, and `tables` and `pictures` arrays when present. For
Langflow, `DoclingDocument.model_validate` requires only `name`. `schema_name`,
`version` and `body` have defaults. If `schema_name` is present it must be
`DoclingDocument`, and `version` must be a string.

**Version.** Langflow loads the document with
`DoclingDocument.model_validate`, and docling-core rejects any document whose
schema is newer than its own: the major versions must match and the document's
minor version must not exceed the SDK's. The script applies the same rule.

| docling-serve emits | Langflow docling-core accepts | Result |
|---|---|---|
| 1.10.0 | 1.10.0 | OK |
| 1.9.0 | 1.10.0 | OK |
| 1.12.0 | 1.10.0 | FAIL: `Doc version 1.12.0 incompatible with SDK schema version 1.10.0` |
| 2.0.0 | 1.10.0 | FAIL |

When the versions are incompatible, the Langflow component catches the
validation error, returns no document, and ingestion fails later with
`Column 'doc' not found in DataFrame. Available columns: []`. The script prints
both errors, as Langflow reports them, under the failing check. Without
`--max-schema` or `--consumer-exec` the script compares against `LF_SCHEMA_DEFAULT`,
defined with `LF_DOCLING_CORE_DEFAULT` at the top of the script; update both when
the Langflow image's docling-core changes.

To read the consumer's schema version by hand:

```bash
oc -n cpd-instance exec deploy/openrag-lf -c langflow -- python -c \
  'from docling_core.types.doc.document import CURRENT_VERSION; print(CURRENT_VERSION)'
```

## Endpoints

```bash
export DOCLING=http://localhost:5001          # DOCLING_SERVE_URL
export AUTH="Authorization: Bearer <jwt>"     # SaaS / on-prem only; drop -H "$AUTH" otherwise
```

OpenRAG sends an `Authorization` header only in SaaS and on-prem run modes,
where it forwards the user's JWT unchanged.

### 1. Health

```bash
curl -sS "$DOCLING/health" -H "$AUTH"
```

The frontend reaches this through the backend proxy in `src/api/docling.py`.

### 2. Version

```bash
curl -sS "$DOCLING/version" -H "$AUTH"
```

The backend uses this for its service status check and diagnostics.

### 3. Submit a conversion

```bash
curl -sS -X POST "$DOCLING/v1/convert/file/async" -H "$AUTH" \
  -F "files=@scripts/docling/data/sample.pdf" \
  -F "to_formats=json" \
  -F "image_export_mode=placeholder" \
  -F "do_ocr=false" \
  -F "ocr_preset=easyocr" \
  -F "do_table_structure=true" \
  -F "do_picture_classification=false" \
  -F "do_picture_description=false"
```

Returns `{"task_id": "..."}`. How OpenRAG fills the form fields:

- `ocr_preset` is `ocrmac` when the backend runs on macOS, `easyocr` otherwise.
- `do_ocr`, `do_table_structure` and the two picture flags come from the
  knowledge settings. Booleans are sent as lowercase strings.
- Configured OCR languages are sent as repeated fields:
  `-F "ocr_lang=en" -F "ocr_lang=fr"`.
- Preview mode sets `image_export_mode=embedded` and adds
  `include_page_images=true` and `include_images=true`.
- With picture descriptions enabled, both picture flags are `true` and a JSON
  string field describes the VLM. For OpenAI:

  ```bash
  -F 'picture_description_api={"url":"https://api.openai.com/v1/chat/completions","headers":{"Authorization":"Bearer sk-..."},"params":{"model":"gpt-4o-mini"}}'
  ```

  Each provider builds a different payload (`_build_docling_options_async`);
  a local model uses `picture_description_local` instead.

### 4. Poll the task status

```bash
curl -sS "$DOCLING/v1/status/poll/<task_id>" -H "$AUTH"
```

Repeat until `task_status` is `success` or `failure`; `started`, `processing`
and `running` mean it is still working.

### 5. Fetch the result

```bash
curl -sS "$DOCLING/v1/result/<task_id>" -H "$AUTH" | jq '.document.json_content | keys'
```

OpenRAG reads only `document.json_content`.

## Error handling in OpenRAG

| Call | Response | OpenRAG behaviour |
|---|---|---|
| submit | 413 | file over docling-serve's upload limit; ingestion fails with a size message |
| poll | 404 | task unknown; the file fails |
| poll | 5xx or network error | treated as still processing; polling continues |
| result | 404 | task expired; the file fails |
| result | 5xx or network error | transient; retried |
