#!/usr/bin/env bash
# Filters as collections: ingest into Legal and Marketing, then search and chat
# scoped to each. Run it whole, or paste one step at a time while presenting.
#
#   export OPENRAG_URL=http://localhost:3000      # the OpenRAG frontend
#   export OPENRAG_API_KEY=orag_...
#   ./demo.sh            # run every step
#   ./demo.sh cleanup    # remove the demo filters and documents
set -euo pipefail

: "${OPENRAG_URL:=http://localhost:3000}"
: "${OPENRAG_API_KEY:?Set OPENRAG_API_KEY to an OpenRAG API key}"
API="$OPENRAG_URL/api/v1"
AUTH=(-H "X-API-Key: $OPENRAG_API_KEY")
DEMO_DIR="${DEMO_DIR:-$(mktemp -d)/filter-collections-demo}"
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
    [[ -n $id ]] && curl -s "${AUTH[@]}" -X DELETE "$API/knowledge-filters/$id" | jq -c .
  done
  rm -f "$STATE"
  exit 0
fi

step "1. Create two legal and two marketing documents"
mkdir -p "$DEMO_DIR" && cd "$DEMO_DIR"
cat > nda-northwind.md <<'EOF'
# Mutual Non-Disclosure Agreement: Northwind Traders
Both parties keep Confidential Information secret for three (3) years after
the last disclosure. Either party may end the agreement with 30 days' written
notice. Governing law: State of Delaware. Disputes go to binding arbitration.
EOF
cat > privacy-policy.md <<'EOF'
# Customer Privacy Policy
We keep customer account data for 24 months after the account closes, then
delete it. Customers can request a copy or deletion of their data at any time;
we respond within 30 days. We never sell personal data to third parties.
EOF
cat > q3-campaign-brief.md <<'EOF'
# Q3 Campaign Brief: Project Aurora
Launch date: September 15. Budget: $250,000, split 60% paid social, 25% search,
15% events. Target audience: operations leads at mid-size logistics firms.
Success metric: 4,000 qualified sign-ups by the end of the quarter.
EOF
cat > brand-voice-guide.md <<'EOF'
# Brand Voice Guide
Write like a helpful expert: plain words, short sentences, no jargon. Primary
color: Aurora Teal (#0F766E). Headlines use sentence case. Every campaign asset
ends with one clear call to action.
EOF
ls -1 "$DEMO_DIR"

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

step "7. Guardrails"
echo "Unknown filter (expect 404, and no task is created):"
curl -s -o /dev/null -w '%{http_code}\n' "${AUTH[@]}" \
  -F "file=@nda-northwind.md" -F "filter_ids=does-not-exist" "$API/documents/ingest"
echo "Filter scoped to PDFs only (expect 400 with scoped_by):"
SCOPED_ID=$(curl -s "${AUTH[@]}" -H 'Content-Type: application/json' \
  -d '{"name":"PDFs only","queryData":{"filters":{"document_types":["application/pdf"]}}}' \
  "$API/knowledge-filters" | jq -r .id)
echo "SCOPED_ID=$SCOPED_ID" >> "$STATE"
curl -s "${AUTH[@]}" -F "file=@nda-northwind.md" -F "filter_ids=$SCOPED_ID" \
  "$API/documents/ingest" | jq -c '{error, scoped_by}'

step "8. A document in both collections"
# Re-uploading replaces the old chunks but keeps the filters they belonged to.
SHARED_TASK=$(curl -s "${AUTH[@]}" \
  -F "file=@nda-northwind.md" -F "filter_ids=$MARKETING_ID" \
  "$API/documents/ingest" | jq -r .task_id)
wait_for_task "$SHARED_TASK"
echo "Legal:";     search "Northwind confidentiality" "$LEGAL_ID"
echo "Marketing:"; search "Northwind confidentiality" "$MARKETING_ID"

step "Done. Run '$0 cleanup' to remove the demo filters and documents."
