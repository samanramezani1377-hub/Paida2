#!/usr/bin/env bash
set -Eeuo pipefail

REPO="samanramezani1377-hub/Paida2"
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BIN_DIR="/usr/local/bin"
ETC_DIR="/etc/paida"
DATA_DIR="/var/lib/paida"
APP_DIR="/opt/paida2"
BASE_URL="https://github.com/${REPO}/releases/latest/download"

log() { printf '[paida-install] %s\n' "$*"; }
die() { printf '[paida-install] ERROR: %s\n' "$*" >&2; exit 1; }

[[ "${EUID}" -eq 0 ]] || die "Run with sudo/root."
for command_name in curl sha256sum docker openssl vespa systemctl; do
  command -v "$command_name" >/dev/null 2>&1 || die "$command_name is required."
done
docker compose version >/dev/null 2>&1 || die "Docker Compose v2 is required."
[[ "$(uname -s)" == "Linux" ]] || die "Only Linux is supported."
[[ "$(uname -m)" == "x86_64" ]] || die "This release currently targets Linux x86_64 only."
[[ -d "${ROOT_DIR}/deploy/vespa-main-search" ]] || die "Run this installer from a Paida2 checkout."

if ! id paida >/dev/null 2>&1; then
  useradd --system --home-dir "${DATA_DIR}" --shell /usr/sbin/nologin paida
fi

install -d -o paida -g paida -m 0750 "${DATA_DIR}/data/backup"
install -d -o root -g root -m 0755 "${BIN_DIR}" "${ETC_DIR}" "${APP_DIR}/deploy" "${APP_DIR}/scripts"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
asset="paida-linux-x86_64"
curl --fail --location --retry 3 "${BASE_URL}/${asset}" -o "${tmp}/${asset}"
curl --fail --location --retry 3 "${BASE_URL}/SHA256SUMS" -o "${tmp}/SHA256SUMS"
grep -E "^[0-9a-fA-F]{64}[[:space:]]+${asset}$" "${tmp}/SHA256SUMS" > "${tmp}/selected.sha256" || die "Checksum for ${asset} not found."
(cd "${tmp}" && sha256sum --check selected.sha256) || die "Binary checksum mismatch."

install -o root -g root -m 0755 "${tmp}/${asset}" "${BIN_DIR}/paida"
cp -a "${ROOT_DIR}/deploy/." "${APP_DIR}/deploy/"
install -o root -g root -m 0755 "${ROOT_DIR}/scripts/deploy-vespa.sh" "${APP_DIR}/scripts/deploy-vespa.sh"

if [[ ! -f "${ETC_DIR}/infra.env" ]]; then
  password="$(openssl rand -hex 32)"
  printf 'POSTGRES_PASSWORD=%s\n' "$password" > "${ETC_DIR}/infra.env"
  chown root:root "${ETC_DIR}/infra.env"
  chmod 0600 "${ETC_DIR}/infra.env"
fi

set -a
# shellcheck disable=SC1091
source "${ETC_DIR}/infra.env"
set +a
[[ "${POSTGRES_PASSWORD:-}" =~ ^[0-9a-f]{64}$ ]] || die "infra.env has an invalid POSTGRES_PASSWORD."

if [[ ! -f "${ETC_DIR}/paida.env" ]]; then
  install -o root -g paida -m 0640 "${APP_DIR}/deploy/paida.env.example" "${ETC_DIR}/paida.env"
fi
tmp_env="$(mktemp)"
if grep -q '^PAIDA_DATABASE_URL=' "${ETC_DIR}/paida.env"; then
  sed "s|^PAIDA_DATABASE_URL=.*|PAIDA_DATABASE_URL=postgresql://paida:${POSTGRES_PASSWORD}@127.0.0.1:5432/paida2|" "${ETC_DIR}/paida.env" > "$tmp_env"
else
  cat "${ETC_DIR}/paida.env" > "$tmp_env"
  printf '\nPAIDA_DATABASE_URL=postgresql://paida:%s@127.0.0.1:5432/paida2\n' "${POSTGRES_PASSWORD}" >> "$tmp_env"
fi
install -o root -g paida -m 0640 "$tmp_env" "${ETC_DIR}/paida.env"
rm -f "$tmp_env"

install -o root -g root -m 0644 "${APP_DIR}/deploy/paida.service" /etc/systemd/system/paida.service
install -o root -g root -m 0644 "${APP_DIR}/deploy/paida-infra.service" /etc/systemd/system/paida-infra.service

systemctl daemon-reload
systemctl enable --now docker
systemctl enable --now paida-infra.service

log "Waiting for Vespa config server and local services..."
for attempt in $(seq 1 90); do
  if curl --fail --silent http://127.0.0.1:19071/state/v1/health >/dev/null \
    && curl --fail --silent http://127.0.0.1:8080/state/v1/health >/dev/null \
    && curl --fail --silent http://127.0.0.1:8081/health >/dev/null; then
    break
  fi
  [[ "$attempt" -lt 90 ]] || die "Infrastructure services did not become healthy. Check docker compose logs."
  sleep 5
done

"${APP_DIR}/scripts/deploy-vespa.sh"
systemctl enable --now paida.service

log "Paida2 installed. Check: sudo -u paida /usr/local/bin/paida check"
log "Create the first admin token: sudo -u paida /usr/local/bin/paida admin-init"
log "Infrastructure status: docker compose --env-file ${ETC_DIR}/infra.env -f ${APP_DIR}/deploy/docker-compose.yml ps"
