#!/usr/bin/env bash
set -Eeuo pipefail

BIN="/usr/local/bin/paida"
ROLLBACK="/usr/local/lib/paida/paida.rollback"

[[ "${EUID}" -eq 0 ]] || { echo "Run with sudo/root." >&2; exit 1; }
[[ -x "${ROLLBACK}" ]] || { echo "No previous binary at ${ROLLBACK}." >&2; exit 1; }

echo "This restores the previous executable only. It does NOT automatically roll back the database schema."
echo "Before proceeding, ensure the current database schema is compatible with the previous version."
read -r -p "Continue? [y/N] " answer
[[ "${answer}" == "y" || "${answer}" == "Y" ]] || exit 1

systemctl stop paida.service
install -o root -g root -m 0755 "${ROLLBACK}" "${BIN}"
systemctl start paida.service
systemctl is-active --quiet paida.service
echo "Previous executable restored. Database was not modified by this script."
