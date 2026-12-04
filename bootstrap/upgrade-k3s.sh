
#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOOTSTRAP_INSTALL_SCRIPT="${SCRIPT_DIR}/install-k3s.sh"

get_channel_version() {
  local channel="$1"
  curl -fsSL -o /dev/null -w '%{url_effective}\n' \
    "https://update.k3s.io/v1-release/channels/${channel}" | awk -F/ '{print $NF}'
}

parse_version() {
  local v="${1#v}"
  v="${v%%+*}"
  local major minor patch
  IFS='.' read -r major minor patch <<<"$v"
  echo "${major:-0} ${minor:-0} ${patch:-0}"
}

version_gt() {
  local a b
  read -r aM aN aP <<<"$(parse_version "$1")"
  read -r bM bN bP <<<"$(parse_version "$2")"

  if (( aM > bM )); then return 0; fi
  if (( aM < bM )); then return 1; fi
  if (( aN > bN )); then return 0; fi
  if (( aN < bN )); then return 1; fi
  if (( aP > bP )); then return 0; fi
  return 1
}

if ! command -v k3s >/dev/null 2>&1; then
  echo "k3s is not installed on this host."
  exit 1
fi

INSTALLED_VERSION="$(k3s --version | awk 'NR==1 {print $3}')"
LATEST_STABLE="$(get_channel_version stable)"

read -r INST_MAJ INST_MIN INST_PAT <<<"$(parse_version "$INSTALLED_VERSION")"
read -r STABLE_MAJ STABLE_MIN STABLE_PAT <<<"$(parse_version "$LATEST_STABLE")"

RECOMMENDED_VERSION="$LATEST_STABLE"
UPGRADE_NOTE=""

if (( STABLE_MAJ > INST_MAJ )) || (( STABLE_MAJ == INST_MAJ && STABLE_MIN > INST_MIN + 1 )); then
  NEXT_MINOR_CHANNEL="v${INST_MAJ}.$((INST_MIN + 1))"
  if RECOMMENDED_VERSION_CANDIDATE="$(get_channel_version "$NEXT_MINOR_CHANNEL" 2>/dev/null)"; then
    RECOMMENDED_VERSION="$RECOMMENDED_VERSION_CANDIDATE"
    UPGRADE_NOTE="Latest stable is more than one minor ahead. Upgrade step-by-step (next allowed: ${NEXT_MINOR_CHANNEL})."
  else
    UPGRADE_NOTE="Latest stable is more than one minor ahead, but next minor channel ${NEXT_MINOR_CHANNEL} was not found."
  fi
fi

echo "Installed k3s version : ${INSTALLED_VERSION}"
echo "Latest stable version : ${LATEST_STABLE}"
echo "Recommended upgrade to: ${RECOMMENDED_VERSION}"
if [[ -n "$UPGRADE_NOTE" ]]; then
  echo "$UPGRADE_NOTE"
fi

if [[ -f "$BOOTSTRAP_INSTALL_SCRIPT" ]]; then
  echo "Bootstrap installer found: ${BOOTSTRAP_INSTALL_SCRIPT}"
  if grep -q 'get\.k3s\.io' "$BOOTSTRAP_INSTALL_SCRIPT"; then
    echo "Bootstrap install method appears to use get.k3s.io"
  fi
else
  echo "Bootstrap installer not found at ${BOOTSTRAP_INSTALL_SCRIPT}"
fi

if ! version_gt "$RECOMMENDED_VERSION" "$INSTALLED_VERSION"; then
  echo "No upgrade available for current upgrade path."
  exit 0
fi

read -r -p "Apply k3s upgrade to ${RECOMMENDED_VERSION}? [y/N]: " APPLY_UPGRADE
if [[ ! "$APPLY_UPGRADE" =~ ^[Yy]$ ]]; then
  echo "Upgrade canceled."
  exit 0
fi

if [[ "$EUID" -ne 0 ]]; then
  if command -v sudo >/dev/null 2>&1; then
    curl -sfL https://get.k3s.io | sudo INSTALL_K3S_VERSION="$RECOMMENDED_VERSION" sh -
  else
    echo "Run as root or install sudo to apply upgrade."
    exit 1
  fi
else
  curl -sfL https://get.k3s.io | INSTALL_K3S_VERSION="$RECOMMENDED_VERSION" sh -
fi

echo "k3s upgrade complete."