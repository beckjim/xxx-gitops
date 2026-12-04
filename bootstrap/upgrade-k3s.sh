#!/usr/bin/env bash
set -euo pipefail

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

SERVICE="${1:-k3s}"
[[ $# -le 1 && ( "$SERVICE" == k3s || "$SERVICE" == k3s-agent ) ]] ||
  fail "Usage: $0 [k3s|k3s-agent]"

get_channel_version() {
  local url version
  url="$(curl -fsSL -o /dev/null -w '%{url_effective}' \
    "https://update.k3s.io/v1-release/channels/$1")" ||
    fail "Could not resolve K3s channel $1."
  version="${url##*/}"
  [[ "$version" =~ ^v[0-9]+\.[0-9]+\.[0-9]+\+k3s[0-9]+$ ]] ||
    fail "Invalid version returned for K3s channel $1: $version"
  echo "$version"
}

parse_version() {
  [[ "$1" =~ ^v([0-9]+)\.([0-9]+)\.([0-9]+)\+k3s([0-9]+)$ ]] ||
    fail "Invalid K3s version: $1"
  printf '%s %s %s %s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" \
    "${BASH_REMATCH[3]}" "${BASH_REMATCH[4]}"
}

version_gt() {
  local -a a b
  local i parsed
  parsed="$(parse_version "$1")"
  read -r -a a <<<"$parsed"
  parsed="$(parse_version "$2")"
  read -r -a b <<<"$parsed"
  for i in 0 1 2 3; do
    if (( 10#${a[i]} > 10#${b[i]} )); then return 0; fi
    if (( 10#${a[i]} < 10#${b[i]} )); then return 1; fi
  done
  return 1
}

command -v k3s >/dev/null 2>&1 || fail "k3s is not installed on this host."
K3S_BINARY="$(readlink -f "$(command -v k3s)")"
INSTALLED_VERSION="$(k3s --version | awk 'NR==1 {print $3}')"
PARSED_VERSION="$(parse_version "$INSTALLED_VERSION")"
read -r INST_MAJ INST_MIN _ _ <<<"$PARSED_VERSION"
LATEST_STABLE="$(get_channel_version stable)"
PARSED_VERSION="$(parse_version "$LATEST_STABLE")"
read -r STABLE_MAJ STABLE_MIN _ _ <<<"$PARSED_VERSION"

RECOMMENDED_VERSION="$LATEST_STABLE"
if (( 10#$STABLE_MAJ > 10#$INST_MAJ )) ||
   (( 10#$STABLE_MAJ == 10#$INST_MAJ && 10#$STABLE_MIN > 10#$INST_MIN + 1 )); then
  NEXT_MINOR_CHANNEL="v${INST_MAJ}.$((10#$INST_MIN + 1))"
  RECOMMENDED_VERSION="$(get_channel_version "$NEXT_MINOR_CHANNEL")"
  PARSED_VERSION="$(parse_version "$RECOMMENDED_VERSION")"
  read -r NEXT_MAJ NEXT_MIN _ _ <<<"$PARSED_VERSION"
  (( 10#$NEXT_MAJ == 10#$INST_MAJ && 10#$NEXT_MIN == 10#$INST_MIN + 1 )) ||
    fail "Channel $NEXT_MINOR_CHANNEL did not resolve to the next minor version."
  echo "Latest stable is more than one minor ahead; upgrading one minor at a time."
fi

echo "Installed k3s version : ${INSTALLED_VERSION}"
echo "Latest stable version : ${LATEST_STABLE}"
echo "Recommended upgrade to: ${RECOMMENDED_VERSION}"

if ! version_gt "$RECOMMENDED_VERSION" "$INSTALLED_VERSION"; then
  echo "No upgrade available for current upgrade path."
  exit 0
fi

SUDO=()
if [[ "$EUID" -ne 0 ]]; then
  command -v sudo >/dev/null 2>&1 || fail "Run as root or install sudo to apply the upgrade."
  SUDO=(sudo -A)
fi

SERVICE_MANAGER=""
if command -v systemctl >/dev/null 2>&1 &&
   EXEC_START="$(systemctl show "$SERVICE.service" --property=ExecStart --value 2>/dev/null)" &&
   [[ "$EXEC_START" == *"path=${K3S_BINARY} ;"* ]]; then
  systemctl is-active --quiet "$SERVICE.service" ||
    fail "$SERVICE.service is not active; refusing to replace its binary."
  SERVICE_MANAGER=systemd
elif command -v rc-service >/dev/null 2>&1 &&
     [[ -f "/etc/init.d/$SERVICE" ]] &&
     grep -Fxq "command=\"${K3S_BINARY}\"" "/etc/init.d/$SERVICE"; then
  rc-service "$SERVICE" status >/dev/null ||
    fail "$SERVICE is not active; refusing to replace its binary."
  SERVICE_MANAGER=openrc
else
  fail "Could not verify that $SERVICE uses $K3S_BINARY. Only standard K3s systemd/OpenRC services are supported."
fi

case "$(uname -m)" in
  x86_64|amd64) ARCH=amd64; BINARY_NAME=k3s ;;
  aarch64|arm64) ARCH=arm64; BINARY_NAME=k3s-arm64 ;;
  arm*) ARCH=arm; BINARY_NAME=k3s-armhf ;;
  s390x) ARCH=s390x; BINARY_NAME=k3s-s390x ;;
  *) fail "Unsupported architecture: $(uname -m)" ;;
esac

command -v sha256sum >/dev/null 2>&1 || fail "sha256sum is required to verify the release."
echo "This replaces $K3S_BINARY and restarts $SERVICE without changing its configuration."
echo "This script does not drain nodes; plan for a brief service interruption."
read -r -p "Apply k3s upgrade to ${RECOMMENDED_VERSION}? [y/N]: " APPLY_UPGRADE
if [[ ! "$APPLY_UPGRADE" =~ ^[Yy]$ ]]; then
  echo "Upgrade canceled."
  exit 0
fi

TMP_DIR="$(mktemp -d)"
STAGED_BINARY=""
cleanup() {
  if [[ -n "$STAGED_BINARY" ]]; then
    "${SUDO[@]}" rm -f -- "$STAGED_BINARY"
  fi
  rm -f -- "$TMP_DIR/$BINARY_NAME" "$TMP_DIR/sha256sum.txt"
  rmdir -- "$TMP_DIR"
}
trap cleanup EXIT

VERSION_URLSAFE="${RECOMMENDED_VERSION/+/%2B}"
RELEASE_URL="https://github.com/k3s-io/k3s/releases/download/${VERSION_URLSAFE}"
curl -fsSL "$RELEASE_URL/sha256sum-${ARCH}.txt" -o "$TMP_DIR/sha256sum.txt" ||
  fail "Could not download the K3s release checksums."
curl -fsSL "$RELEASE_URL/$BINARY_NAME" -o "$TMP_DIR/$BINARY_NAME" ||
  fail "Could not download the K3s release binary."
EXPECTED_HASH="$(awk -v name="$BINARY_NAME" '$2 == name {print $1}' "$TMP_DIR/sha256sum.txt")"
[[ "$EXPECTED_HASH" =~ ^[[:xdigit:]]{64}$ ]] ||
  fail "Release checksum for $BINARY_NAME is missing or invalid."
ACTUAL_HASH="$(sha256sum "$TMP_DIR/$BINARY_NAME")"
[[ "${ACTUAL_HASH%% *}" == "$EXPECTED_HASH" ]] ||
  fail "Downloaded K3s binary checksum does not match the release."

STAGED_BINARY="$("${SUDO[@]}" mktemp "${K3S_BINARY}.upgrade.XXXXXXXX")"
"${SUDO[@]}" install -m 755 "$TMP_DIR/$BINARY_NAME" "$STAGED_BINARY"
"${SUDO[@]}" mv -f -- "$STAGED_BINARY" "$K3S_BINARY"
STAGED_BINARY=""

if [[ "$SERVICE_MANAGER" == systemd ]]; then
  "${SUDO[@]}" systemctl restart "$SERVICE.service" ||
    fail "Binary upgraded, but $SERVICE.service failed to restart. Investigate the service before proceeding."
  systemctl is-active --quiet "$SERVICE.service" ||
    fail "Binary upgraded, but $SERVICE.service is not active."
else
  "${SUDO[@]}" rc-service "$SERVICE" restart ||
    fail "Binary upgraded, but $SERVICE failed to restart. Investigate the service before proceeding."
  rc-service "$SERVICE" status >/dev/null ||
    fail "Binary upgraded, but $SERVICE is not active."
fi

echo "k3s binary upgraded and $SERVICE restarted. Verify node readiness and workloads."
