#!/usr/bin/env bash
# Exercise every docling-serve endpoint OpenRAG calls, in the order OpenRAG
# calls them, and print a verdict plus a sample response for each. Then check
# that the returned DoclingDocument has the shape OpenRAG reads and a schema
# version the consumer (Langflow's docling-core) accepts.
# Endpoints and form fields mirror src/services/docling_service.py.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_FILE="$SCRIPT_DIR/data/sample.pdf"
# ── Expected versions: UPDATE when the OpenRAG Langflow image changes ──────
# Dockerfile.langflow pins only "docling-core<3.0.0", so the schema Langflow
# accepts depends on the docling-core resolved at build time. Read the real
# values from a running pod with:
#   oc -n <ns> exec deploy/openrag-lf -c langflow -- python -c 'import importlib.metadata as m; from docling_core.types.doc.document import CURRENT_VERSION; print(m.version("docling-core"), CURRENT_VERSION)'
# Last verified 2026-12-01 against openrag-lf on the ool CPD cluster.
LF_DOCLING_CORE_DEFAULT=2.105.0   # docling-core in the OpenRAG Langflow image
LF_SCHEMA_DEFAULT=1.10.0          # highest DoclingDocument schema it accepts

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

  -u, --url URL        docling-serve base URL (default: \$DOCLING_SERVE_URL or http://localhost:5001)
  -a, --auth VALUE     Authorization header value. A bare token gets a "Bearer " prefix.
                       (default: \$DOCLING_AUTH). Only needed in SaaS / on-prem mode.
  -f, --file PATH      document to convert (default: data/sample.pdf next to this script)
      --ocr            send do_ocr=true (default false)
      --no-tables      send do_table_structure=false (default true)
      --preview        use OpenRAG preview-mode options (embedded images, page images)
  -t, --timeout SECS   max seconds to wait for the conversion (default 300)
  -o, --out PATH       save the full /v1/result JSON to PATH
  -k, --insecure       skip TLS verification
      --max-schema VER highest DoclingDocument schema Langflow accepts
                       (default: \$DOCLING_MAX_SCHEMA, else $LF_SCHEMA_DEFAULT, the schema of the
                       docling-core shipped in the OpenRAG Langflow image)
      --consumer-exec CMD
                       command prefix that runs python in the Langflow pod; the script
                       reads its docling-core schema and uses it instead. Example:
                       "oc -n cpd-instance exec deploy/openrag-lf -c langflow --"
      --expect-text STR
                       fail unless STR appears in the extracted text items (smoke tests on a
                       known fixture; leave unset for arbitrary documents)
      --self-test      run the schema compatibility tests offline and exit
  -h, --help           show this help

Exit code: 0 if every check passed (COMPATIBLE), 1 otherwise (NOT COMPATIBLE), 2 on bad usage.
EOF
}

BASE_URL="${DOCLING_SERVE_URL:-http://localhost:5001}"
AUTH="${DOCLING_AUTH:-}"
FILE="$DEFAULT_FILE"
DO_OCR=false
DO_TABLES=true
PREVIEW=false
TIMEOUT=300
OUT=""
INSECURE=()
MAX_SCHEMA="${DOCLING_MAX_SCHEMA:-}"
MAX_SCHEMA_SOURCE="--max-schema / \$DOCLING_MAX_SCHEMA"
CONSUMER_EXEC=""
SELF_TEST=false
EXPECT_TEXT=""

while [ $# -gt 0 ]; do
  case "$1" in
    -u|--url) BASE_URL="$2"; shift 2 ;;
    -a|--auth) AUTH="$2"; shift 2 ;;
    -f|--file) FILE="$2"; shift 2 ;;
    --ocr) DO_OCR=true; shift ;;
    --no-tables) DO_TABLES=false; shift ;;
    --preview) PREVIEW=true; shift ;;
    -t|--timeout) TIMEOUT="$2"; shift 2 ;;
    -o|--out) OUT="$2"; shift 2 ;;
    -k|--insecure) INSECURE=(-k); shift ;;
    --max-schema) MAX_SCHEMA="$2"; shift 2 ;;
    --consumer-exec) CONSUMER_EXEC="$2"; shift 2 ;;
    --expect-text) EXPECT_TEXT="$2"; shift 2 ;;
    --self-test) SELF_TEST=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

for bin in curl jq; do
  command -v "$bin" >/dev/null || { echo "Missing dependency: $bin" >&2; exit 2; }
done
[[ "$TIMEOUT" =~ ^[1-9][0-9]{0,4}$ ]] || { echo "Invalid --timeout: $TIMEOUT (whole seconds, 1-99999)" >&2; exit 2; }

# Same rule as docling-core's DoclingDocument.check_version_is_compatible:
# majors must match and the document minor must not exceed the consumer's.
# schema_compatible DOC_VERSION CONSUMER_VERSION -> 0 ok, 1 incompatible; reason in SCHEMA_REASON
SEMVER_RE='^([0-9]+)\.([0-9]+)\.([0-9]+)'
schema_compatible() {
  local doc="$1" sdk="$2" dmaj dmin smaj smin
  if ! [[ "$doc" =~ $SEMVER_RE ]]; then SCHEMA_REASON="document version '$doc' is not X.Y.Z"; return 1; fi
  dmaj="${BASH_REMATCH[1]}"; dmin="${BASH_REMATCH[2]}"
  if ! [[ "$sdk" =~ $SEMVER_RE ]]; then SCHEMA_REASON="consumer version '$sdk' is not X.Y.Z"; return 1; fi
  smaj="${BASH_REMATCH[1]}"; smin="${BASH_REMATCH[2]}"
  if [ "$dmaj" -ne "$smaj" ] || [ "$dmin" -gt "$smin" ]; then
    SCHEMA_REASON="Doc version $doc incompatible with SDK schema version $sdk"
    return 1
  fi
  SCHEMA_REASON="schema $doc is readable by consumer schema $sdk"
  return 0
}

# OpenRAG backend contract: src/services/docling_service.py
# (_extract_document_json_content) rejects a failed status, errors, or a null
# json_content; src/utils/document_processing.py iterates texts, tables and
# pictures; src/services/ingest_preview_service.py counts pages.
# document_processing.py uses dict.get(key, []), so an omitted list is fine but
# a present null is not. The preview uses `or`, so a null pages is fine.
# The backend never loads docling-core, so it does not care about the version.
# A jq failure (body is not JSON) is reported as a problem, never as a pass.
# be_problems RESULT_JSON_FILE -> one problem per line, nothing if OK
be_problems() {
  jq -r '
    def need(c; msg): if c then empty else msg end;
    def list(d; k): need((d | has(k) | not) or ((d[k] | type) == "array"); "json_content.\(k) is not an array");
    need(.status != "failure"; "status is failure"),
    need(((.errors // []) | length) == 0; "errors is not empty: \(.errors)"),
    ((.document.json_content // null) as $d |
     if ($d | type) != "object" then "document.json_content is missing or not an object"
     else
       list($d; "texts"), list($d; "tables"), list($d; "pictures"),
       need(($d.pages // {} | type) == "object"; "json_content.pages is not an object")
     end)
  ' "$1" 2>/dev/null || echo "result is not valid JSON"
}

# Smoke-test content check: does any extracted text item contain the marker?
# text_missing RESULT_JSON_FILE MARKER -> 0 if found, 1 if absent or unreadable
text_missing() {
  jq -e --arg m "$2" '[(.document.json_content.texts // [])[] | (.text // "") | select(contains($m))] | length > 0' "$1" >/dev/null 2>&1 && return 1
  return 0
}

# Langflow contract: the DoclingRemoteComponent in flows/ingestion_flow.json
# loads json_content with docling-core's DoclingDocument.model_validate. Of the
# top-level fields only `name` is required; schema_name, version and body have
# defaults. When present, schema_name must be "DoclingDocument", version a
# string, and body an object with a string self_ref. The version value is
# checked separately by schema_compatible.
# lf_problems RESULT_JSON_FILE -> one problem per line, nothing if OK
lf_problems() {
  jq -r '
    def need(c; msg): if c then empty else msg end;
    (.document.json_content // null) as $d |
    if ($d | type) != "object" then "document.json_content is missing or not an object"
    else
      need(($d.name | type) == "string"; "json_content.name: Field required"),
      need(($d | has("schema_name") | not) or $d.schema_name == "DoclingDocument"; "json_content.schema_name: Input should be '"'"'DoclingDocument'"'"', got \($d.schema_name)"),
      need(($d | has("version") | not) or ($d.version | type) == "string"; "json_content.version: Input should be a valid string"),
      need(($d | has("body") | not) or ($d.body | type) == "object" and ($d.body.self_ref | type) == "string"; "json_content.body.self_ref: Field required")
    end
  ' "$1" 2>/dev/null || echo "result is not valid JSON"
}

# What Langflow reports when DoclingDocument.model_validate rejects the result:
# the component logs the error, returns no document, and the next component
# fails on the empty table (lakehouse/tracker#111103).
# lf_failure REASON
lf_failure() {
  echo "  ${RED}Langflow ingestion will fail:${RESET}"
  echo "    DoclingRemoteComponent: Error validating the document. 1 validation error for DoclingDocument: $1"
  echo "    Error building Component Export DoclingDocument:"
  echo "    Error running method \"as_dataframe\": Column 'doc' not found in DataFrame. Available columns: []"
}

if [ "$SELF_TEST" = true ]; then
  pass=0; fail=0
  expect() { # expect WANT(ok|fail) LABEL CMD...
    local want="$1" label="$2"; shift 2
    if "$@"; then got=ok; else got=fail; fi
    if [ "$got" = "$want" ]; then pass=$((pass + 1)); echo "  ok    $label"
    else fail=$((fail + 1)); echo "  FAIL  $label (wanted $want, got $got)"; fi
  }
  echo "schema_compatible"
  expect ok   "1.10.0 read by 1.10.0 (same)"              schema_compatible 1.10.0 1.10.0
  expect ok   "1.9.0 read by 1.10.0 (older minor)"        schema_compatible 1.9.0 1.10.0
  expect ok   "1.10.7 read by 1.10.0 (patch ignored)"     schema_compatible 1.10.7 1.10.0
  expect fail "1.12.0 read by 1.10.0 (newer minor)"       schema_compatible 1.12.0 1.10.0
  expect fail "1.11.0 read by 1.10.0 (one minor ahead)"   schema_compatible 1.11.0 1.10.0
  expect fail "2.0.0 read by 1.10.0 (newer major)"        schema_compatible 2.0.0 1.10.0
  expect fail "1.10.0 read by 2.0.0 (older major)"        schema_compatible 1.10.0 2.0.0
  expect fail "garbage version"                           schema_compatible abc 1.10.0
  schema_compatible 1.12.0 1.10.0
  expect ok   "reason matches docling-core wording"       test "$SCHEMA_REASON" = "Doc version 1.12.0 incompatible with SDK schema version 1.10.0"

  F="$(mktemp)"
  # shellcheck disable=SC2329  # invoked indirectly through expect
  be_ok() { printf '%s' "$1" > "$F"; [ -z "$(be_problems "$F")" ]; }
  # shellcheck disable=SC2329  # invoked indirectly through expect
  lf_ok() { printf '%s' "$1" > "$F"; [ -z "$(lf_problems "$F")" ]; }
  GOOD='{"status":"success","errors":[],"document":{"json_content":{"schema_name":"DoclingDocument","version":"1.12.0","name":"sample","texts":[],"tables":[],"pictures":[],"pages":{},"body":{"self_ref":"#/body","name":"_root_"}}}}'

  echo "OpenRAG BE expected schema (be_problems)"
  expect ok   "valid result"                         be_ok "$GOOD"
  expect ok   "schema version is irrelevant to BE"   be_ok '{"status":"success","document":{"json_content":{"version":"9.9.9","texts":[]}}}'
  expect fail "status failure"                       be_ok '{"status":"failure","document":{"json_content":{}}}'
  expect fail "errors present"                       be_ok '{"status":"success","errors":[{"error_message":"boom"}],"document":{"json_content":{}}}'
  expect fail "json_content null"                    be_ok '{"status":"success","document":{"json_content":null}}'
  expect fail "document missing"                     be_ok '{"status":"success"}'
  expect fail "texts not an array"                   be_ok '{"status":"success","document":{"json_content":{"texts":{}}}}'
  expect fail "pages not an object"                  be_ok '{"status":"success","document":{"json_content":{"pages":[]}}}'
  expect fail "texts present but null"               be_ok '{"status":"success","document":{"json_content":{"texts":null}}}'
  expect ok   "pages present but null"               be_ok '{"status":"success","document":{"json_content":{"pages":null}}}'
  expect fail "json_content true"                    be_ok '{"status":"success","document":{"json_content":true}}'
  expect fail "not JSON"                             be_ok 'not json'

  echo "Langflow DoclingDocument shape (lf_problems, same outcome as DoclingDocument.model_validate)"
  expect ok   "valid DoclingDocument"                lf_ok "$GOOD"
  expect ok   "only name (other fields default)"     lf_ok '{"document":{"json_content":{"name":"sample"}}}'
  expect fail "json_content null"                    lf_ok '{"document":{"json_content":null}}'
  expect fail "name missing"                         lf_ok '{"document":{"json_content":{"schema_name":"DoclingDocument","version":"1.10.0"}}}'
  expect fail "wrong schema_name"                    lf_ok '{"document":{"json_content":{"schema_name":"Other","version":"1.0.0","name":"sample"}}}'
  expect fail "schema_name null"                     lf_ok '{"document":{"json_content":{"schema_name":null,"name":"sample"}}}'
  expect fail "version not a string"                 lf_ok '{"document":{"json_content":{"version":1.12,"name":"sample"}}}'
  expect fail "version null"                         lf_ok '{"document":{"json_content":{"version":null,"name":"sample"}}}'
  expect fail "body without self_ref"                lf_ok '{"document":{"json_content":{"name":"sample","body":{}}}}'
  expect fail "body null"                            lf_ok '{"document":{"json_content":{"name":"sample","body":null}}}'
  expect fail "json_content true"                    lf_ok '{"document":{"json_content":true}}'
  expect fail "not JSON"                             lf_ok 'not json'

  echo "text_missing (--expect-text)"
  # shellcheck disable=SC2329  # invoked indirectly through expect
  has_text() { printf '%s' "$1" > "$F"; ! text_missing "$F" "$2"; }
  T='{"document":{"json_content":{"texts":[{"text":"UNIQUE TOKEN: DOCLING-CHECK-001"}]}}}'
  expect ok   "marker present"                       has_text "$T" DOCLING-CHECK-001
  expect fail "marker absent"                        has_text "$T" DOCLING-CHECK-002
  expect fail "no texts"                             has_text '{"document":{"json_content":{"texts":[]}}}' DOCLING-CHECK-001
  expect fail "json_content null"                    has_text '{"document":{"json_content":null}}' DOCLING-CHECK-001
  expect fail "not JSON"                             has_text 'not json' DOCLING-CHECK-001
  rm -f "$F"

  echo; echo "$pass passed, $fail failed"
  [ "$fail" = 0 ]; exit $?
fi

[ -f "$FILE" ] || { echo "File not found: $FILE" >&2; exit 2; }

BASE_URL="${BASE_URL%/}"
HEADERS=()
if [ -n "$AUTH" ]; then
  case "$AUTH" in *" "*) ;; *) AUTH="Bearer $AUTH" ;; esac
  HEADERS=(-H "Authorization: $AUTH")
fi

# OpenRAG picks the OCR engine from the backend host OS.
if [ "$(uname -s)" = "Darwin" ]; then OCR_PRESET=ocrmac; else OCR_PRESET=easyocr; fi

if [ -t 1 ]; then
  GREEN=$'\033[32m'; RED=$'\033[31m'; YELLOW=$'\033[33m'; DIM=$'\033[2m'; BOLD=$'\033[1m'; RESET=$'\033[0m'
else
  GREEN=""; RED=""; YELLOW=""; DIM=""; BOLD=""; RESET=""
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
BODY="$TMP/body"
RESULTS=()
FAILED=0

# request METHOD URL [curl args...] -> sets HTTP_CODE, ELAPSED; body in $BODY
# A nonzero curl exit (e.g. transfer cut after the status line) is HTTP 000.
request() {
  local method="$1" url="$2"; shift 2
  local meta rc
  meta="$(curl -sS "${INSECURE[@]+"${INSECURE[@]}"}" "${HEADERS[@]+"${HEADERS[@]}"}" \
    -X "$method" -o "$BODY" -w '%{http_code} %{time_total}' --max-time 120 "$@" "$url" 2>"$TMP/err")"
  rc=$?
  HTTP_CODE="${meta%% *}"
  ELAPSED="${meta##* }"
  if [ "$rc" -ne 0 ] || [ -z "$HTTP_CODE" ] || [ "$HTTP_CODE" = "000" ]; then
    HTTP_CODE="000"; ELAPSED="-"
    cp "$TMP/err" "$BODY"
  fi
}

# Pretty-print the body (JSON if possible), capped at $1 lines.
sample() {
  local max="${1:-15}" lines
  if jq -e . "$BODY" >/dev/null 2>&1; then
    jq . "$BODY" > "$TMP/pretty"
  else
    cp "$BODY" "$TMP/pretty"
  fi
  lines=$(wc -l < "$TMP/pretty" | tr -d ' ')
  head -n "$max" "$TMP/pretty" | cut -c1-200 | sed "s/^/    ${DIM}│${RESET} /"
  [ "$lines" -gt "$max" ] && echo "    ${DIM}│ … ($((lines - max)) more lines)${RESET}"
  return 0
}

record() { # record STATUS NAME DETAIL   (STATUS: OK, FAIL)
  RESULTS+=("$1|$2|$3")
  case "$1" in
    OK) echo "  ${GREEN}OK${RESET}    $2 ${DIM}($3)${RESET}" ;;
    *) FAILED=1; echo "  ${RED}FAIL${RESET}  $2 ${DIM}($3)${RESET}" ;;
  esac
}

step() { echo; echo "${BOLD}[$1] $2${RESET}"; echo "  ${DIM}$3${RESET}"; }

hint() { # hint HTTP_CODE
  case "$1" in
    000) echo "  ${YELLOW}hint:${RESET} no connection. Is docling-serve running at $BASE_URL? From inside the backend container use its service name, not localhost." ;;
    401|403) echo "  ${YELLOW}hint:${RESET} auth rejected. Pass a valid JWT with -a (SaaS / on-prem only)." ;;
    404) echo "  ${YELLOW}hint:${RESET} endpoint or task not found. Check the base URL has no extra path and the docling-serve version supports the async API." ;;
    413) echo "  ${YELLOW}hint:${RESET} file larger than docling-serve's upload limit." ;;
    5*) echo "  ${YELLOW}hint:${RESET} docling-serve error. Check its logs." ;;
  esac
}

echo "${BOLD}docling-serve API check${RESET}"
echo "  base url : $BASE_URL"
echo "  auth     : $([ -n "$AUTH" ] && echo "Authorization: ${AUTH:0:14}…" || echo none)"
echo "  file     : $FILE ($(wc -c < "$FILE" | tr -d ' ') bytes)"
echo "  options  : do_ocr=$DO_OCR ocr_preset=$OCR_PRESET do_table_structure=$DO_TABLES preview=$PREVIEW"
if [ -n "$CONSUMER_EXEC" ]; then LF_DESC="read from: $CONSUMER_EXEC"
elif [ -n "$MAX_SCHEMA" ]; then LF_DESC="<= $MAX_SCHEMA (--max-schema)"
else LF_DESC="<= $LF_SCHEMA_DEFAULT (default, docling-core $LF_DOCLING_CORE_DEFAULT)"; fi
echo "  LF schema: $LF_DESC"

# 1. Health ---------------------------------------------------------------
step 1 "Health" "GET $BASE_URL/health"
request GET "$BASE_URL/health"
sample 10
if [ "$HTTP_CODE" = 200 ]; then record OK "health" "HTTP 200, ${ELAPSED}s"
else record FAIL "health" "HTTP $HTTP_CODE"; hint "$HTTP_CODE"; fi

# 2. Version --------------------------------------------------------------
step 2 "Version" "GET $BASE_URL/version"
request GET "$BASE_URL/version"
sample 12
DOCLING_CORE="$(jq -r '."docling-core" // empty' "$BODY" 2>/dev/null)"
DOCLING_SERVE="$(jq -r '."docling-serve" // empty' "$BODY" 2>/dev/null)"
if [ "$HTTP_CODE" = 200 ]; then record OK "version" "HTTP 200, docling-core ${DOCLING_CORE:-unknown}, ${ELAPSED}s"
else record FAIL "version" "HTTP $HTTP_CODE"; hint "$HTTP_CODE"; fi

# 3. Submit conversion ----------------------------------------------------
step 3 "Submit conversion" "POST $BASE_URL/v1/convert/file/async (multipart)"
FORM=(
  -F "files=@$FILE"
  -F "to_formats=json"
  -F "do_ocr=$DO_OCR"
  -F "ocr_preset=$OCR_PRESET"
  -F "do_table_structure=$DO_TABLES"
  -F "do_picture_classification=false"
  -F "do_picture_description=false"
)
if [ "$PREVIEW" = true ]; then
  FORM+=(-F "image_export_mode=embedded" -F "include_page_images=true" -F "include_images=true")
else
  FORM+=(-F "image_export_mode=placeholder")
fi
request POST "$BASE_URL/v1/convert/file/async" "${FORM[@]}"
sample 12
TASK_ID="$(jq -r '.task_id // empty' "$BODY" 2>/dev/null)"
if [ "$HTTP_CODE" = 200 ] && [ -n "$TASK_ID" ]; then
  record OK "convert/file/async" "task_id=$TASK_ID, ${ELAPSED}s"
else
  record FAIL "convert/file/async" "HTTP $HTTP_CODE, no task_id"; hint "$HTTP_CODE"
fi

# 4. Poll status ----------------------------------------------------------
if [ -n "$TASK_ID" ]; then
  step 4 "Poll status" "GET $BASE_URL/v1/status/poll/$TASK_ID (every 1s, up to ${TIMEOUT}s)"
  START=$(date +%s)
  STATUS=""; LAST=""
  while :; do
    REMAINING=$(( TIMEOUT - ($(date +%s) - START) ))
    if [ "$REMAINING" -le 0 ]; then STATUS="timeout"; break; fi
    # Later --max-time wins in curl: cap this request at the time left.
    request GET "$BASE_URL/v1/status/poll/$TASK_ID" --max-time "$REMAINING"
    if [ "$HTTP_CODE" = 200 ]; then
      STATUS="$(jq -r '.task_status // "unknown"' "$BODY")"
      POS="$(jq -r '.task_position // empty' "$BODY")"
      if [ "$STATUS" != "$LAST" ]; then
        echo "  ${DIM}$(( $(date +%s) - START ))s  task_status=$STATUS${POS:+ queue_position=$POS}${RESET}"
        LAST="$STATUS"
      fi
      case "$STATUS" in success|failure) break ;; esac
    elif [ "$HTTP_CODE" = 404 ]; then
      STATUS="not_found"; break
    elif [[ "$HTTP_CODE" == 4* ]]; then
      # Like OpenRAG: any other 4xx fails at once.
      STATUS="http_$HTTP_CODE"; break
    fi
    # OpenRAG treats 5xx and network errors as transient and keeps polling.
    sleep 1
  done
  WAITED=$(( $(date +%s) - START ))
  sample 12
  if [ "$STATUS" = success ]; then
    record OK "status/poll" "success after ${WAITED}s"
  else
    record FAIL "status/poll" "task_status=$STATUS after ${WAITED}s"
    [ "$STATUS" = failure ] && jq -r '.errors // .error // .task_meta // empty' "$BODY" 2>/dev/null | sed 's/^/  /'
    [ "$STATUS" = not_found ] && hint 404
    [[ "$STATUS" == http_4* ]] && hint "${STATUS#http_}"
  fi
else
  step 4 "Poll status" "skipped: no task_id"
  record FAIL "status/poll" "skipped"
fi

# 5. Fetch result ---------------------------------------------------------
if [ "${STATUS:-}" = success ]; then
  step 5 "Fetch result" "GET $BASE_URL/v1/result/$TASK_ID"
  request GET "$BASE_URL/v1/result/$TASK_ID"
  if [ -n "$OUT" ]; then
    if cp "$BODY" "$OUT" 2>"$TMP/err"; then echo "  ${DIM}full result saved to $OUT${RESET}"
    else record FAIL "save result" "could not write $OUT: $(head -1 "$TMP/err")"; fi
  fi
  if [ "$HTTP_CODE" = 200 ] && jq -e '.document.json_content' "$BODY" >/dev/null 2>&1; then
    # OpenRAG only reads document.json_content; summarise it rather than dump it.
    jq -r '
      .document.json_content as $d |
      "  status          : \(.status // "n/a")",
      "  processing_time : \(.processing_time // "n/a")s",
      "  document name   : \($d.name // "n/a")",
      "  pages           : \(($d.pages // {}) | length)",
      "  text items      : \(($d.texts // []) | length)",
      "  tables          : \(($d.tables // []) | length)",
      "  pictures        : \(($d.pictures // []) | length)",
      "  first texts     :",
      (($d.texts // [])[:5][] | "    - [\(.label)] \(.text[:120])")
    ' "$BODY"
    TEXTS="$(jq '(.document.json_content.texts // []) | length' "$BODY")"
    record OK "result" "HTTP 200, ${TEXTS} text items, ${ELAPSED}s"
    [ "$TEXTS" = 0 ] && echo "  ${YELLOW}note:${RESET} no text extracted. Scanned PDFs need --ocr."
  else
    sample 15
    if [ "$HTTP_CODE" = 200 ]; then
      record FAIL "result" "HTTP 200 but document.json_content missing"
    else
      record FAIL "result" "HTTP $HTTP_CODE"; hint "$HTTP_CODE"
    fi
  fi
else
  step 5 "Fetch result" "skipped: conversion did not succeed"
  record FAIL "result" "skipped"
fi

# 5b. Expected text (smoke fixtures only) ---------------------------------
if [ -n "$EXPECT_TEXT" ]; then
  if [ "$HTTP_CODE" = 200 ] && [ "${STATUS:-}" = success ] && ! text_missing "$BODY" "$EXPECT_TEXT"; then
    record OK "expected text" "found '$EXPECT_TEXT'"
  else
    record FAIL "expected text" "'$EXPECT_TEXT' not found in extracted text"
  fi
fi

# 6. OpenRAG backend schema -----------------------------------------------
step 6 "OpenRAG BE expected schema" "fields src/services read from /v1/result (no docling-core, version not checked)"
if [ "$HTTP_CODE" = 200 ] && [ "${STATUS:-}" = success ]; then
  PROBLEMS="$(be_problems "$BODY")"
  if [ -z "$PROBLEMS" ]; then
    record OK "BE schema" "status, json_content, texts/tables/pictures/pages as the backend reads them"
  else
    while IFS= read -r p; do echo "  - $p"; done <<<"$PROBLEMS"
    record FAIL "BE schema" "$(echo "$PROBLEMS" | head -1)"
  fi
else
  echo "  skipped: no result to inspect"
  record FAIL "BE schema" "no result"
fi

# 7. Langflow schema ------------------------------------------------------
# Langflow validates json_content with its docling-core, which rejects any
# document whose schema is newer than its own; the component then yields an
# empty table and ingestion fails with "Column 'doc' not found".
step 7 "Langflow DoclingDocument schema" "shape DoclingDocument.model_validate needs, and emitted schema vs Langflow's docling-core"
if [ "$HTTP_CODE" = 200 ] && [ "${STATUS:-}" = success ]; then
  PROBLEMS="$(lf_problems "$BODY")"
  if [ -z "$PROBLEMS" ]; then
    record OK "LF schema shape" "name present; schema_name and version valid or defaulted"
  else
    while IFS= read -r p; do echo "  - $p"; done <<<"$PROBLEMS"
    record FAIL "LF schema shape" "$(echo "$PROBLEMS" | head -1)"
    lf_failure "$(echo "$PROBLEMS" | head -1)"
  fi

  DOC_SCHEMA="$(jq -r '.document.json_content.version // empty' "$BODY" 2>/dev/null)"
  echo "  docling-serve emits : DoclingDocument ${DOC_SCHEMA:-(no version; docling-core defaults it)} (docling-core ${DOCLING_CORE:-unknown})"

  if [ -n "$CONSUMER_EXEC" ]; then
    read -r -a EXEC_ARGS <<<"$CONSUMER_EXEC"
    CONSUMER_INFO="$("${EXEC_ARGS[@]}" python -c 'import importlib.metadata as m
from docling_core.types.doc.document import CURRENT_VERSION
print(m.version("docling-core"), CURRENT_VERSION)' 2>"$TMP/consumer_err")"
    if [ -n "$CONSUMER_INFO" ]; then
      read -r CONSUMER_CORE CONSUMER_SCHEMA <<<"$CONSUMER_INFO"
      [ -n "$MAX_SCHEMA" ] && [ "$MAX_SCHEMA" != "$CONSUMER_SCHEMA" ] && \
        echo "  ${YELLOW}note:${RESET} --max-schema $MAX_SCHEMA ignored; using $CONSUMER_SCHEMA read from the Langflow pod"
      MAX_SCHEMA="$CONSUMER_SCHEMA"
      MAX_SCHEMA_SOURCE="docling-core $CONSUMER_CORE in the Langflow pod"
    else
      sed 's/^/  /' "$TMP/consumer_err" | tail -3
      record FAIL "LF consumer" "could not read docling-core from: $CONSUMER_EXEC"
    fi
  fi
  if [ -z "$MAX_SCHEMA" ]; then
    MAX_SCHEMA="$LF_SCHEMA_DEFAULT"
    MAX_SCHEMA_SOURCE="script default: docling-core $LF_DOCLING_CORE_DEFAULT; update LF_SCHEMA_DEFAULT at the top of this script, or use --consumer-exec"
  fi
  echo "  tested against       : Langflow DoclingDocument schema <= $MAX_SCHEMA ($MAX_SCHEMA_SOURCE)"

  # docling-core fills a missing version with its own CURRENT_VERSION.
  if schema_compatible "${DOC_SCHEMA:-$MAX_SCHEMA}" "$MAX_SCHEMA"; then
    record OK "LF schema version" "$SCHEMA_REASON"
  else
    record FAIL "LF schema version" "$SCHEMA_REASON"
    lf_failure "version: Value error, $SCHEMA_REASON"
    echo "  ${YELLOW}hint:${RESET} upgrade docling-core in the Langflow image to a release whose schema is >= $DOC_SCHEMA,"
    echo "        or pin docling-serve to an image that emits schema <= $MAX_SCHEMA."
  fi
else
  echo "  skipped: no result to inspect"
  record FAIL "LF schema" "no result"
fi

# Summary -----------------------------------------------------------------
echo
echo "${BOLD}Summary${RESET}"
for r in "${RESULTS[@]}"; do
  IFS='|' read -r st name detail <<<"$r"
  case "$st" in OK) c="$GREEN" ;; *) c="$RED" ;; esac
  printf '  %s%-4s%s  %-20s %s\n' "$c" "$st" "$RESET" "$name" "$detail"
done
echo
VERSIONS="docling-serve ${DOCLING_SERVE:-unknown}, docling-core ${DOCLING_CORE:-unknown}, schema ${DOC_SCHEMA:-unknown}; Langflow accepts <= ${MAX_SCHEMA:-unknown}"
if [ "$FAILED" = 0 ]; then
  echo "${GREEN}${BOLD}COMPATIBLE${RESET}: docling-serve at $BASE_URL works with the OpenRAG backend and Langflow ($VERSIONS)."
  exit 0
fi
echo "${RED}${BOLD}NOT COMPATIBLE${RESET}: do not upgrade to this docling-serve ($VERSIONS). See the FAIL lines above."
exit 1
