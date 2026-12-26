#!/usr/bin/env bash
# update.sh            build the checked-out code and switch to it
# update.sh rollback   return to the previous binary
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
bin=/usr/local/bin/paida2

healthy() {
  # shellcheck disable=SC1091
  local addr
  addr=$(. /etc/paida2/paida.env 2>/dev/null; echo "${PAIDA_ADDR:-127.0.0.1:8080}")
  for _ in $(seq 60); do
    curl -fsS "http://$addr/health" >/dev/null 2>&1 && return 0
    sleep 5
  done
  return 1
}

if [[ ${1:-} == rollback ]]; then
  [[ -x $bin.previous ]] || { echo "no previous version" >&2; exit 1; }
  install -m 755 "$bin.previous" "$bin"
  systemctl restart paida2
  healthy
  exit
fi

cargo build --locked --release
runuser -u paida -- env PAIDA_BACKUP_DIR=/var/lib/paida2/backup "$bin" --data /var/lib/paida2/data backup
cp -p "$bin" "$bin.previous"
install -m 755 target/release/paida "$bin"
systemctl restart paida2
if ! healthy; then
  echo "new version is not healthy; rolling back" >&2
  install -m 755 "$bin.previous" "$bin"
  systemctl restart paida2
  exit 1
fi
