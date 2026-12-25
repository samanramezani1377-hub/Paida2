#!/usr/bin/env bash
set -Eeuo pipefail

REPO="samanramezani1377-hub/Paida2"
BIN="/usr/local/bin/paida"
ROLLBACK="/usr/local/lib/paida/paida.rollback"
BASE_URL="https://github.com/${REPO}/releases/latest/download"
SERVICE="paida.service"

log() { printf '[paida-update] %s\n' "$*"; }
die() { printf '[paida-update] ERROR: %s\n' "$*" >&2; exit 1; }

[[ "${EUID}" -eq 0 ]] || die "Run with sudo/root."
[[ -x "${BIN}" ]] || die "Paida binary not found at ${BIN}."
[[ "$(uname -s)" == "Linux" && "$(uname -m)" == "x86_64" ]] || die "Only Linux x86_64 is supported."
command -v curl >/dev/null 2>&1 || die "curl is required."
command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required."

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
asset="paida-linux-x86_64"
curl --fail --location --retry 3 "${BASE_URL}/${asset}" -o "${tmp}/${asset}"
curl --fail --location --retry 3 "${BASE_URL}/SHA256SUMS" -o "${tmp}/SHA256SUMS"
grep -E "^[0-9a-fA-F]{64}[[:space:]]+*?${asset}$" "${tmp}/SHA256SUMS" > "${tmp}/selected.sha256" || die "Checksum for ${asset} not found."
(cd "${tmp}" && sha256sum --check selected.sha256) || die "Binary checksum mismatch."

# Snapshot the current executable before stopping service. Database backup is also
# created before the update so a schema migration can be recovered deliberately.
install -D -o root -g root -m 0755 "${BIN}" "${ROLLBACK}.new"
mv -f "${ROLLBACK}.new" "${ROLLBACK}"
backup_dir="/var/lib/paida/data/backup"
install -d -o paida -g paida -m 0750 "${backup_dir}"
backup_file="${backup_dir}/pre-update-$(date -u +%Y%m%dT%H%M%SZ).db"
if [[ -f /etc/paida/paida.env ]]; then
  set -a
  # shellcheck disable=SC1091
  source /etc/paida/paida.env
  set +a
fi
data_dir="${PAIDA_DATA_DIR:-/var/lib/paida/data}"
runuser -u paida -- "${BIN}" backup --output "${backup_file}" || die "Pre-update DB backup failed; update cancelled."

systemctl stop "${SERVICE}"
install -o root -g root -m 0755 "${tmp}/${asset}" "${BIN}"
if systemctl start "${SERVICE}" && systemctl is-active --quiet "${SERVICE}"; then
  log "Update installed. Previous executable retained at ${ROLLBACK}."
  log "Pre-update database backup: ${backup_file}"
else
  log "New service did not start; restoring previous executable."
  systemctl stop "${SERVICE}" || true
  install -o root -g root -m 0755 "${ROLLBACK}" "${BIN}"
  systemctl start "${SERVICE}" || true
  die "Software rollback attempted. If the new version changed the DB schema, inspect the backup before further action."
fi
