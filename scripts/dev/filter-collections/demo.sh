#!/usr/bin/env bash
# Filters as collections: ingest into Legal and Marketing, add and remove a
# document afterwards, then search and chat scoped to each. Run it whole, or
# paste one step at a time while presenting.
#
#   export OPENRAG_URL=http://localhost:3000      # the OpenRAG frontend
#   export OPENRAG_API_KEY=orag_...
#   ./demo.sh            # run every step
#   ./demo.sh cleanup    # remove the demo filters and documents
#
# The backend must run with OPENRAG_FILTER_COLLECTIONS_ENABLED=true, or every
# ingest with filter_ids returns 400. Step 0 checks this before changing
# anything. Set DEMO_NO_PAUSE=1 to skip the pause at the UI step.
#
# The same calls are in filter-collections.postman_collection.json, to send
# one at a time from Postman. README.md has the presenter notes.
set -euo pipefail

: "${OPENRAG_URL:=http://localhost:3000}"
: "${OPENRAG_API_KEY:?Set OPENRAG_API_KEY to an OpenRAG API key}"
API="$OPENRAG_URL/api/v1"
AUTH=(-H "X-API-Key: $OPENRAG_API_KEY")
DEMO_DIR="$(cd "$(dirname "$0")" && pwd)/documents"
STATE="${STATE_FILE:-${TMPDIR:-/tmp}/filter-collections-demo.env}"
FILES=(nda-northwind.md privacy-policy.md q3-campaign-brief.md brand-voice-guide.md)

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

wait_for_task() {
  local task_id=$1 status
  for _ in $(seq 1 120); do
    status=$(curl -s "${AUTH[@]}" "$API/tasks/$task_id" | jq -r .status)
    case $status in
      completed) echo "task $task_id: completed"; return 0 ;;
      failed) echo "task $task_id: failed"; return 1 ;;
    esac
    sleep 2
  done
  echo "task $task_id: still $status after 4 minutes"; return 1
}

search() {  # search <query> [filter_id]
  local body
  if [[ -n ${2:-} ]]; then
    body=$(jq -n --arg q "$1" --arg f "$2" '{query: $q, filter_id: $f, limit: 20}')
  else
    body=$(jq -n --arg q "$1" '{query: $q, limit: 20}')
  fi
  curl -s "${AUTH[@]}" -H 'Content-Type: application/json' -d "$body" "$API/search" \
    | jq '[.results[].filename] | unique'
}

filter_docs() {  # filter_docs <filter_id> <add|remove> <document>...
  local id=$1 action=$2
  shift 2
  curl -s "${AUTH[@]}" -H 'Content-Type: application/json' \
    -d "$(jq -n --arg a "$action" '{action: $a, documents: $ARGS.positional}' --args "$@")" \
    "$API/knowledge-filters/$id/documents"
}

if [[ ${1:-} == cleanup ]]; then
  # shellcheck disable=SC1090
  source "$STATE"
  step "Delete the demo documents"
  for f in "${FILES[@]}"; do
    curl -s "${AUTH[@]}" -X DELETE -H 'Content-Type: application/json' \
      -d "$(jq -n --arg f "$f" '{filename: $f}')" "$API/documents" | jq -c .
  done
  step "Delete the demo filters"
  for id in "$LEGAL_ID" "$MARKETING_ID" "${SCOPED_ID:-}"; do
    if [[ -n $id ]]; then
      curl -s "${AUTH[@]}" -X DELETE "$API/knowledge-filters/$id" | jq -c .
    fi
  done
  rm -f "$STATE"
  exit 0
fi

cd "$DEMO_DIR"

step "0. Preflight: the stack is up and collection filters are enabled"
# Ingest into a filter that doesn't exist. With the flag on, this is a 404 and
# nothing is created. With it off, the flag check answers first with a 400.
PREFLIGHT_BODY=$(mktemp)
PREFLIGHT_CODE=$(curl -s -o "$PREFLIGHT_BODY" -w '%{http_code}' "${AUTH[@]}" \
  -F "file=@nda-northwind.md" -F "filter_ids=preflight-check" \
  "$API/documents/ingest" || true)
case $PREFLIGHT_CODE in
  404) echo "OK: filter_ids is accepted on ingest." ;;
  400) echo "Collection filters are off. Set OPENRAG_FILTER_COLLECTIONS_ENABLED=true"
       echo "and restart the backend (under Compose, recreate the backend container)."
       jq -c . "$PREFLIGHT_BODY" 2>/dev/null || cat "$PREFLIGHT_BODY"; exit 1 ;;
  401|403) echo "The API key was rejected ($PREFLIGHT_CODE). Check OPENRAG_API_KEY and its scopes."
       exit 1 ;;
  000) echo "Nothing answered at $OPENRAG_URL. Is the stack running?"; exit 1 ;;
  *) echo "Unexpected $PREFLIGHT_CODE from the preflight ingest:"
     cat "$PREFLIGHT_BODY"; exit 1 ;;
esac
rm -f "$PREFLIGHT_BODY"

step "1. Two legal and two marketing documents"
head -n 1 ./*.md

step "2. Create the Legal and Marketing filters"
QUERY_DATA='{"query":"","filters":{"data_sources":["*"],"document_types":["*"],"owners":["*"],"connector_types":["*"]},"limit":10,"scoreThreshold":0}'
create_filter() {
  curl -s "${AUTH[@]}" -H 'Content-Type: application/json' \
    -d "$(jq -n --arg n "$1" --arg d "$2" --argjson q "$QUERY_DATA" \
      '{name: $n, description: $d, queryData: $q}')" \
    "$API/knowledge-filters" | jq -r .id
}
LEGAL_ID=$(create_filter "Legal" "Contracts and policies")
MARKETING_ID=$(create_filter "Marketing" "Campaigns and brand")
printf 'LEGAL_ID=%s\nMARKETING_ID=%s\n' "$LEGAL_ID" "$MARKETING_ID" | tee "$STATE"

step "3. Ingest each set of documents into its filter"
LEGAL_TASK=$(curl -s "${AUTH[@]}" \
  -F "file=@nda-northwind.md" -F "file=@privacy-policy.md" \
  -F "filter_ids=$LEGAL_ID" \
  "$API/documents/ingest" | jq -r .task_id)
MARKETING_TASK=$(curl -s "${AUTH[@]}" \
  -F "file=@q3-campaign-brief.md" -F "file=@brand-voice-guide.md" \
  -F "filter_ids=$MARKETING_ID" \
  "$API/documents/ingest" | jq -r .task_id)
wait_for_task "$LEGAL_TASK"
wait_for_task "$MARKETING_TASK"

step "4. Each filter now carries its membership condition"
for id in "$LEGAL_ID" "$MARKETING_ID"; do
  curl -s "${AUTH[@]}" "$API/knowledge-filters/$id" \
    | jq -c '{name: .filter.name, labels: (.filter.query_data | fromjson | .filters.labels)}'
done

QUESTION="What are the key dates, numbers and deadlines?"
step "5. Search everything (no filter): all four documents"
search "$QUESTION"
step "   Search with the Legal filter: legal documents only"
search "$QUESTION" "$LEGAL_ID"
step "   Search with the Marketing filter: marketing documents only"
search "$QUESTION" "$MARKETING_ID"

step "6. Chat scoped to Legal"
curl -s "${AUTH[@]}" -H 'Content-Type: application/json' \
  -d "$(jq -n --arg f "$LEGAL_ID" \
    '{message: "Summarize our obligations and deadlines.", filter_id: $f}')" \
  "$API/chat" | jq '{response, sources: ([.sources[].filename] | unique)}'

step "7. The same filters in the UI"
cat <<EOF
Open $OPENRAG_URL and show:
  - Filter list: Legal and Marketing read "Collection", not "All sources".
  - Knowledge page, Legal selected: the table lists only nda-northwind.md and privacy-policy.md.
    Switch to Marketing: only the two marketing documents.
  - Open the Legal filter's panel: it notes that the filter covers only documents
    added to it. Change its color and save; membership stays.
  - Chat with Legal selected: "Summarize our obligations and deadlines."
    Sources are the legal documents only, as in step 6.
EOF
if [[ -t 0 && -z ${DEMO_NO_PAUSE:-} ]]; then
  read -r -p "Press Enter to continue..." _
fi

step "8. Guardrails"
echo "Unknown filter (expect 404, and no task is created):"
curl -s -o /dev/null -w '%{http_code}\n' "${AUTH[@]}" \
  -F "file=@nda-northwind.md" -F "filter_ids=does-not-exist" "$API/documents/ingest"
echo "Ingest into a filter scoped to PDFs only (expect 400 with scoped_by):"
SCOPED_ID=$(curl -s "${AUTH[@]}" -H 'Content-Type: application/json' \
  -d '{"name":"PDFs only","queryData":{"filters":{"document_types":["application/pdf"]}}}' \
  "$API/knowledge-filters" | jq -r .id)
echo "SCOPED_ID=$SCOPED_ID" >> "$STATE"
curl -s "${AUTH[@]}" -F "file=@nda-northwind.md" -F "filter_ids=$SCOPED_ID" \
  "$API/documents/ingest" | jq -c '{error, scoped_by}'
echo "Add an existing document to the same filter (expect the same 400):"
filter_docs "$SCOPED_ID" add nda-northwind.md | jq -c '{error, scoped_by}'

NDA_QUERY="Northwind confidentiality"
step "9. Add the NDA to Marketing without re-uploading it"
# missing-file.md isn't in the index, so it comes back under not_found.
filter_docs "$MARKETING_ID" add nda-northwind.md missing-file.md \
  | jq -c '{updated, unchanged, not_found, failed}'
echo "Legal:";     search "$NDA_QUERY" "$LEGAL_ID"
echo "Marketing:"; search "$NDA_QUERY" "$MARKETING_ID"
echo "Send the same add again: nothing changes, so the NDA is under unchanged."
filter_docs "$MARKETING_ID" add nda-northwind.md | jq -c '{updated, unchanged}'

step "10. Remove the NDA from Marketing"
filter_docs "$MARKETING_ID" remove nda-northwind.md \
  | jq -c '{updated, unchanged, not_found, failed}'
echo "Marketing (no NDA):"; search "$NDA_QUERY" "$MARKETING_ID"
echo "Legal (still has it):"; search "$NDA_QUERY" "$LEGAL_ID"

step "Done. Run '$0 cleanup' to remove the demo filters and documents."
