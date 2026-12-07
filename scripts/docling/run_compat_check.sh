#!/usr/bin/env bash
# Docling API compatibility check: start docling-serve with the launcher pins,
# convert the bundled sample PDF through the real HTTP API, then validate the
# result with DoclingDocument.model_validate inside the OpenRAG Langflow image.
#
# Usage: LANGFLOW_IMAGE=<image> scripts/docling/run_compat_check.sh [OUT_DIR]
# Exit: 0 compatible, 2 bad DOCLING_READY_TIMEOUT, other nonzero on any startup/readiness, request, conversion, validation,
#       timeout, expected-text or consumer-discovery failure.
# Diagnostics land in OUT_DIR (default: docling-compat-out).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="${LANGFLOW_IMAGE:?set LANGFLOW_IMAGE to the OpenRAG Langflow image (e.g. langflowai/openrag-langflow:latest)}"
OUT_DIR="${1:-$ROOT/docling-compat-out}"
PORT="${DOCLING_PORT:-5001}"
START_TIMEOUT="${DOCLING_START_TIMEOUT:-600}"   # first run downloads packages
CONVERT_TIMEOUT="${DOCLING_CONVERT_TIMEOUT:-300}"
# Extra grace after the launcher returns: it reports success while the child is
# alive even if its own port wait expired. Additional to START_TIMEOUT.
READY_TIMEOUT="${DOCLING_READY_TIMEOUT:-30}"
[[ "$READY_TIMEOUT" =~ ^[1-9][0-9]{0,3}$ ]] || {
  echo "ERROR: invalid DOCLING_READY_TIMEOUT '$READY_TIMEOUT' (whole seconds, 1-9999)" >&2; exit 2; }
MARKER="DOCLING-CHECK-001"                      # text inside the bundled sample.pdf

mkdir -p "$OUT_DIR"; chmod a+rx "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
# Only this run knows this fresh directory. Never share the user's PID file.
STATE_DIR="$(mktemp -d "$OUT_DIR/.docling-state.XXXXXX")" || exit 1
DOCLING_LOG="$STATE_DIR/docling-serve.log"

fail() { echo "ERROR: $*" >&2; exit 1; }

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  [ -f "$DOCLING_LOG" ] && cp "$DOCLING_LOG" "$OUT_DIR/docling-serve.log" 2>/dev/null
  (cd "$ROOT" && uv run python scripts/docling_ctl.py stop --state-dir "$STATE_DIR") >>"$OUT_DIR/stop.log" 2>&1 || true
  echo "diagnostics: $OUT_DIR (exit $rc)"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

command -v uv >/dev/null || fail "uv is required"
command -v docker >/dev/null || fail "docker is required"
command -v jq >/dev/null || fail "jq is required"

# This is a diagnostic check, not an ownership check. If another caller wins
# the port afterwards, our private launcher state still cannot adopt it.
if curl -fsS -m 3 "http://localhost:$PORT/health" >/dev/null 2>&1; then
  fail "something already answers on port $PORT; stop it or set DOCLING_PORT"
fi

# 1. Consumer discovery: the real docling-core inside the Langflow image.
echo "== consumer: $IMAGE"
CONSUMER="$(docker run --rm --entrypoint python "$IMAGE" -c 'import importlib.metadata as m
from docling_core.types.doc.document import CURRENT_VERSION
print(m.version("docling-core"), CURRENT_VERSION)' 2>"$OUT_DIR/consumer-discovery.err")" \
  || { cat "$OUT_DIR/consumer-discovery.err" >&2; fail "could not read docling-core from $IMAGE"; }
read -r CORE_VERSION SCHEMA_VERSION <<<"$CONSUMER"
[[ "$SCHEMA_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "unexpected consumer output: '$CONSUMER'"
echo "Langflow image docling-core $CORE_VERSION, DoclingDocument schema $SCHEMA_VERSION" | tee "$OUT_DIR/consumer-version.txt"

# 2. Start docling-serve with the launcher pins (src/tui/managers/docling_manager.py).
echo "== starting docling-serve"
(cd "$ROOT" && uv run python scripts/docling_ctl.py start --state-dir "$STATE_DIR" --port "$PORT" --timeout "$START_TIMEOUT") 2>&1 | tee "$OUT_DIR/start.log"
[ "${PIPESTATUS[0]}" = 0 ] || fail "docling-serve failed to start (see $OUT_DIR/start.log)"

# 2b. Readiness gate: the launcher exits 0 while the child is alive, even if the
# port never opened. Not-ready is a startup failure, not an incompatibility.
echo "== waiting for docling-serve health (up to ${READY_TIMEOUT}s)"
ready=0
SECONDS=0
while :; do
  code="$(curl -sS -o /dev/null -w '%{http_code}' --connect-timeout 2 --max-time 3 \
    "http://localhost:$PORT/health" 2>/dev/null)" || code=""
  if [ "$code" = "200" ]; then ready=1; break; fi
  [ "$SECONDS" -ge "$READY_TIMEOUT" ] && break
  sleep 1
done
[ "$ready" = 1 ] || fail "docling-serve did not become ready within ${READY_TIMEOUT}s after launcher startup (see $OUT_DIR/start.log and $OUT_DIR/docling-serve.log)"

# 3. Existing checker against the real service; pipefail-safe through tee.
echo "== API check"
"$ROOT/scripts/docling/check_docling_api.sh" -u "http://localhost:$PORT" -t "$CONVERT_TIMEOUT" \
  --max-schema "$SCHEMA_VERSION" --expect-text "$MARKER" -o "$OUT_DIR/result.json" 2>&1 | tee "$OUT_DIR/checker.log"
[ "${PIPESTATUS[0]}" = 0 ] || fail "check_docling_api.sh reported NOT COMPATIBLE (see $OUT_DIR/checker.log)"
[ -s "$OUT_DIR/result.json" ] || fail "no result saved at $OUT_DIR/result.json"
chmod a+r "$OUT_DIR/result.json"

# 4. Real consumer validation in a short-lived container (no Langflow server).
echo "== DoclingDocument.model_validate in $IMAGE"
docker run --rm --entrypoint python \
  -v "$ROOT/scripts/docling:/check:ro" -v "$OUT_DIR:/out:ro" "$IMAGE" \
  /check/validate_docling_result.py /out/result.json 2>&1 | tee "$OUT_DIR/validation.log"
[ "${PIPESTATUS[0]}" = 0 ] || fail "Langflow-side validation failed (see $OUT_DIR/validation.log)"

echo "COMPATIBLE: docling-serve output is consumable by $IMAGE"
