#!/usr/bin/env bash
# Exercise every docling-serve endpoint OpenRAG calls, in the order OpenRAG
# calls them, and print a verdict plus a sample response for each.
# Endpoints and form fields mirror src/services/docling_service.py.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
DEFAULT_FILE="$REPO_ROOT/frontend/tests/test-data/test_chunk_search.pdf"

usage() {
  cat <<EOF
Usage: $(basename "$0") [options]

  -u, --url URL        docling-serve base URL (default: \$DOCLING_SERVE_URL or http://localhost:5001)
  -a, --auth VALUE     Authorization header value. A bare token gets a "Bearer " prefix.
                       (default: \$DOCLING_AUTH). Only needed in SaaS / on-prem mode.
  -f, --file PATH      document to convert (default: frontend/tests/test-data/test_chunk_search.pdf)
      --ocr            send do_ocr=true (default false)
      --no-tables      send do_table_structure=false (default true)
      --preview        use OpenRAG preview-mode options (embedded images, page images)
  -t, --timeout SECS   max seconds to wait for the conversion (default 300)
  -o, --out PATH       save the full /v1/result JSON to PATH
  -k, --insecure       skip TLS verification
  -h, --help           show this help

Exit code: 0 if every check passed, 1 otherwise, 2 on bad usage.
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
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

for bin in curl jq; do
  command -v "$bin" >/dev/null || { echo "Missing dependency: $bin" >&2; exit 2; }
done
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
request() {
  local method="$1" url="$2"; shift 2
  local meta
  meta="$(curl -sS "${INSECURE[@]+"${INSECURE[@]}"}" "${HEADERS[@]+"${HEADERS[@]}"}" \
    -X "$method" -o "$BODY" -w '%{http_code} %{time_total}' --max-time 120 "$@" "$url" 2>"$TMP/err")"
  HTTP_CODE="${meta%% *}"
  ELAPSED="${meta##* }"
  if [ -z "$HTTP_CODE" ] || [ "$HTTP_CODE" = "000" ]; then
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

record() { # record STATUS NAME DETAIL
  RESULTS+=("$1|$2|$3")
  if [ "$1" = OK ]; then
    echo "  ${GREEN}OK${RESET}    $2 ${DIM}($3)${RESET}"
  else
    FAILED=1
    echo "  ${RED}FAIL${RESET}  $2 ${DIM}($3)${RESET}"
  fi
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
if [ "$HTTP_CODE" = 200 ]; then record OK "version" "HTTP 200, ${ELAPSED}s"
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
    request GET "$BASE_URL/v1/status/poll/$TASK_ID"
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
    fi
    # OpenRAG treats 5xx and network errors as transient and keeps polling.
    if [ $(( $(date +%s) - START )) -ge "$TIMEOUT" ]; then STATUS="timeout"; break; fi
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
  fi
else
  step 4 "Poll status" "skipped: no task_id"
  record FAIL "status/poll" "skipped"
fi

# 5. Fetch result ---------------------------------------------------------
if [ "${STATUS:-}" = success ]; then
  step 5 "Fetch result" "GET $BASE_URL/v1/result/$TASK_ID"
  request GET "$BASE_URL/v1/result/$TASK_ID"
  [ -n "$OUT" ] && cp "$BODY" "$OUT" && echo "  ${DIM}full result saved to $OUT${RESET}"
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

# Summary -----------------------------------------------------------------
echo
echo "${BOLD}Summary${RESET}"
for r in "${RESULTS[@]}"; do
  IFS='|' read -r st name detail <<<"$r"
  if [ "$st" = OK ]; then c="$GREEN"; else c="$RED"; fi
  printf '  %s%-4s%s  %-20s %s\n' "$c" "$st" "$RESET" "$name" "$detail"
done
echo
if [ "$FAILED" = 0 ]; then
  echo "${GREEN}${BOLD}OK${RESET}: docling-serve at $BASE_URL works for OpenRAG."
  exit 0
fi
echo "${RED}${BOLD}FAILED${RESET}: see the steps above."
exit 1
