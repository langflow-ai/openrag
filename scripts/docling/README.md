# docling-serve API check

OpenRAG calls five docling-serve endpoints. `check_docling_api.sh` calls each one
the way the backend does and prints a verdict and a sample response per step.
Use it to confirm a docling-serve instance works before pointing OpenRAG at it.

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
```

| Option | Default | Meaning |
|---|---|---|
| `-u, --url` | `$DOCLING_SERVE_URL`, else `http://localhost:5001` | docling-serve base URL |
| `-a, --auth` | `$DOCLING_AUTH` | `Authorization` value; a bare token gets `Bearer ` prepended |
| `-f, --file` | `frontend/tests/test-data/test_chunk_search.pdf` (27 KB, 3 pages) | document to convert |
| `--ocr` | off | send `do_ocr=true` (needed for scanned PDFs) |
| `--no-tables` | tables on | send `do_table_structure=false` |
| `--preview` | off | use OpenRAG's preview-mode options |
| `-t, --timeout` | `300` | seconds to wait for the conversion |
| `-o, --out` | none | save the full `/v1/result` JSON |
| `-k, --insecure` | off | skip TLS verification |

The script exits `0` when all five checks pass and `1` when any fails. Every
failure prints a hint for its HTTP status. When conversion succeeds it summarises
`document.json_content`: page, text, table and picture counts, plus the first
five text items.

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
  -F "files=@./sample.pdf" \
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
