#!/usr/bin/env bash
set -Eeuo pipefail

REPO="samanramezani1377-hub/Paida2"
BIN_DIR="/usr/local/bin"
LIB_DIR="/usr/local/lib/paida"
ETC_DIR="/etc/paida"
DATA_DIR="/var/lib/paida"
SERVICE_FILE="/etc/systemd/system/paida.service"
BASE_URL="https://github.com/${REPO}/releases/latest/download"

log() { printf '[paida-install] %s\n' "$*"; }
die() { printf '[paida-install] ERROR: %s\n' "$*" >&2; exit 1; }

[[ "${EUID}" -eq 0 ]] || die "Run with sudo/root."
command -v curl >/dev/null 2>&1 || die "curl is required."
command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required."
[[ "$(uname -s)" == "Linux" ]] || die "Only Linux is supported by this installer."
[[ "$(uname -m)" == "x86_64" ]] || die "This release currently targets Linux x86_64 only."

if ! id paida >/dev/null 2>&1; then
  useradd --system --home-dir "${DATA_DIR}" --shell /usr/sbin/nologin paida
fi

install -d -o paida -g paida -m 0750 "${DATA_DIR}/data" "${DATA_DIR}/data/index" "${DATA_DIR}/data/backup"
install -d -o root -g root -m 0755 "${BIN_DIR}" "${LIB_DIR}" "${ETC_DIR}"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
asset="paida-linux-x86_64"
curl --fail --location --retry 3 "${BASE_URL}/${asset}" -o "${tmp}/${asset}"
curl --fail --location --retry 3 "${BASE_URL}/SHA256SUMS" -o "${tmp}/SHA256SUMS"
grep -E "^[0-9a-fA-F]{64}[[:space:]]+*?${asset}$" "${tmp}/SHA256SUMS" > "${tmp}/selected.sha256" || die "Checksum for ${asset} not found."
(cd "${tmp}" && sha256sum --check selected.sha256) || die "Binary checksum mismatch."

install -o root -g root -m 0755 "${tmp}/${asset}" "${BIN_DIR}/paida"
install -o root -g root -m 0644 "$(dirname "$0")/../deploy/paida.service" "${SERVICE_FILE}"

if [[ ! -f "${ETC_DIR}/paida.env" ]]; then
  install -o root -g paida -m 0640 "$(dirname "$0")/../deploy/paida.env.example" "${ETC_DIR}/paida.env"
fi

systemctl daemon-reload
systemctl enable --now paida.service
log "Paida2 installed. Check: sudo -u paida /usr/local/bin/paida check"
log "Create the first admin token: sudo -u paida /usr/local/bin/paida admin-init"
