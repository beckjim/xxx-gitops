#!/usr/bin/env bash
# Lookup-only Renovate scan of the Argo CD Applications in this repository.
# With --apply, the found updates are written to the checkout (uncommitted).
set -euo pipefail

# Parse the workflow before running it so edits during a scan cannot corrupt
# Bash's subsequent reads of this file. Exit inside the block for the same reason.
{
usage() {
  cat <<'EOF'
Usage: renovate/scan.sh [--apply] [--types patch,minor,major] [--app NAME]... [repository-dir]

  --apply        Write available updates to targetRevision in the checkout (not committed).
  --types LIST   Update types to apply (default: patch,minor,major). Requires --apply.
  --app NAME     Only apply updates for this Application; repeatable. Requires --apply.
EOF
}

APPLY=0
APPLY_ARGS=()
REPO_ARG=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --types|--app)
      [[ $# -ge 2 ]] || { echo "ERROR: $1 needs a value." >&2; usage >&2; exit 1; }
      APPLY_ARGS+=("$1" "$2"); shift ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "ERROR: unknown option $1" >&2; usage >&2; exit 1 ;;
    *)
      [[ -z "$REPO_ARG" ]] || { echo "ERROR: only one repository-dir is allowed." >&2; exit 1; }
      REPO_ARG="$1" ;;
  esac
  shift
done
if [[ $APPLY -eq 0 && ${#APPLY_ARGS[@]} -gt 0 ]]; then
  echo "ERROR: --types and --app require --apply." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${REPO_ARG:-$SCRIPT_DIR/..}" && pwd)"
IMAGE="${RENOVATE_IMAGE:-docker.io/renovate/renovate:45.24.5}"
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
if [[ -n "${GITHUB_COM_TOKEN:-}" ]]; then
  ENV_ARGS+=(-e GITHUB_COM_TOKEN)
fi

echo "Scanning $REPO_DIR with $IMAGE ($ENGINE)"
echo "Output: $RUN_DIR"

if ! python3 "$SCRIPT_DIR/check_version.py" "$IMAGE" 2>&1 | tee "$RUN_DIR/renovate-version.txt"; then
  echo "WARNING: Continuing the scan without a Renovate version check." >&2
fi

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

if [[ $APPLY -eq 1 ]]; then
  echo
  "$PYTHON" "$SCRIPT_DIR/apply.py" "$RUN_DIR/report.json" "$REPO_DIR" "${APPLY_ARGS[@]}" | tee "$RUN_DIR/apply.txt"
  exit "${PIPESTATUS[0]}"
fi

exit 0
}
