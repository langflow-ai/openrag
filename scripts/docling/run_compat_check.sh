#!/usr/bin/env bash
# Docling API compatibility check: start docling-serve with the launcher pins,
# convert the bundled sample PDF through the real HTTP API, then validate the
# result with DoclingDocument.model_validate inside the OpenRAG Langflow image.
#
# Usage: LANGFLOW_IMAGE=<image> scripts/docling/run_compat_check.sh [OUT_DIR]
# Exit: 0 compatible, nonzero on any startup, request, conversion, validation,
#       timeout, expected-text or consumer-discovery failure.
# Diagnostics land in OUT_DIR (default: docling-compat-out).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IMAGE="${LANGFLOW_IMAGE:?set LANGFLOW_IMAGE to the OpenRAG Langflow image (e.g. langflowai/openrag-langflow:latest)}"
OUT_DIR="${1:-$ROOT/docling-compat-out}"
PORT="${DOCLING_PORT:-5001}"
START_TIMEOUT="${DOCLING_START_TIMEOUT:-600}"   # first run downloads packages
CONVERT_TIMEOUT="${DOCLING_CONVERT_TIMEOUT:-300}"
MARKER="DOCLING-CHECK-001"                      # text inside the bundled sample.pdf
DOCLING_LOG="$HOME/.openrag/tui/docling-serve.log"

mkdir -p "$OUT_DIR"; chmod a+rx "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
STARTED=0

fail() { echo "ERROR: $*" >&2; exit 1; }

cleanup() {
  local rc=$?
  [ -f "$DOCLING_LOG" ] && cp "$DOCLING_LOG" "$OUT_DIR/docling-serve.log" 2>/dev/null
  if [ "$STARTED" = 1 ]; then
    (cd "$ROOT" && uv run python scripts/docling_ctl.py stop) >>"$OUT_DIR/stop.log" 2>&1 || true
  fi
  echo "diagnostics: $OUT_DIR (exit $rc)"
  exit "$rc"
}
trap cleanup EXIT

command -v uv >/dev/null || fail "uv is required"
command -v docker >/dev/null || fail "docker is required"
command -v jq >/dev/null || fail "jq is required"

# Never adopt or stop a docling-serve this script did not start. docling_ctl
# tracks one instance per user via ~/.openrag/tui/.docling.pid, so check both
# the PID-file state and the port before starting anything.
if (cd "$ROOT" && uv run python scripts/docling_ctl.py status) >/dev/null 2>&1; then
  fail "a docling-serve is already running (PID file ~/.openrag/tui/.docling.pid); stop it with 'make docling-stop' first"
fi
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
STARTED=1   # from here on a (possibly half-started) instance is ours to stop
(cd "$ROOT" && uv run python scripts/docling_ctl.py start --port "$PORT" --timeout "$START_TIMEOUT") 2>&1 | tee "$OUT_DIR/start.log"
[ "${PIPESTATUS[0]}" = 0 ] || fail "docling-serve failed to start (see $OUT_DIR/start.log)"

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
