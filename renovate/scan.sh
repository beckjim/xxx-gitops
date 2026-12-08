#!/usr/bin/env bash
# Lookup-only Renovate scan of the Argo CD Applications in this repository.
# Usage: renovate/scan.sh [repository-dir]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${1:-$SCRIPT_DIR/..}" && pwd)"
IMAGE="${RENOVATE_IMAGE:-docker.io/renovate/renovate:45.15.1}"
OUTPUT_DIR="${OUTPUT_DIR:-$SCRIPT_DIR/output}"
RUN_DIR="$OUTPUT_DIR/$(date -u +%Y%m%dT%H%M%SZ)"

if [[ -n "${CONTAINER_ENGINE:-}" ]]; then
  ENGINE="$CONTAINER_ENGINE"
elif command -v docker >/dev/null 2>&1; then
  ENGINE=docker
elif command -v podman >/dev/null 2>&1; then
  ENGINE=podman
else
  echo "ERROR: docker or podman is required (or set CONTAINER_ENGINE)." >&2
  exit 1
fi
command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 is required." >&2; exit 1; }
[[ -f "$SCRIPT_DIR/config.json" ]] || { echo "ERROR: $SCRIPT_DIR/config.json is missing." >&2; exit 1; }
mkdir -p "$RUN_DIR"

if [[ "$(basename "$ENGINE")" == podman ]]; then
  USER_ARGS=(--userns=keep-id)
else
  USER_ARGS=(--user "$(id -u):$(id -g)")
fi

ENV_ARGS=()
# Pass the token by name only so its value never appears in the process list.
if [[ -n "${RENOVATE_GITHUB_COM_TOKEN:-}" ]]; then
  ENV_ARGS+=(-e RENOVATE_GITHUB_COM_TOKEN)
fi

echo "Scanning $REPO_DIR with $IMAGE ($ENGINE)"
echo "Output: $RUN_DIR"

set +e
"$ENGINE" run --rm \
  "${USER_ARGS[@]}" \
  -e HOME=/tmp/renovate-home \
  -e LOG_LEVEL="${LOG_LEVEL:-info}" \
  -e RENOVATE_CONFIG_FILE=/config/config.json \
  -e RENOVATE_BASE_DIR=/tmp/renovate \
  -e GIT_CONFIG_COUNT=1 \
  -e GIT_CONFIG_KEY_0=safe.directory \
  -e GIT_CONFIG_VALUE_0='*' \
  "${ENV_ARGS[@]}" \
  -v "$SCRIPT_DIR/config.json:/config/config.json:ro" \
  -v "$REPO_DIR:/workspace:ro" \
  -v "$RUN_DIR:/output" \
  -w /workspace \
  "$IMAGE" 2>&1 | tee "$RUN_DIR/renovate.log"
STATUS=${PIPESTATUS[0]}
set -e

if [[ $STATUS -ne 0 || ! -s "$RUN_DIR/report.json" ]]; then
  echo "ERROR: Renovate failed (exit $STATUS); see $RUN_DIR/renovate.log" >&2
  exit 1
fi

PYTHON=/usr/bin/python3
"$PYTHON" -m json.tool --indent 2 "$RUN_DIR/report.json" > "$RUN_DIR/report.json.tmp"
mv "$RUN_DIR/report.json.tmp" "$RUN_DIR/report.json"
$PYTHON "$SCRIPT_DIR/summarize.py" "$RUN_DIR/report.json" "$REPO_DIR" | tee "$RUN_DIR/summary.txt"
