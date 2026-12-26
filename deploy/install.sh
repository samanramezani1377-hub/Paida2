#!/usr/bin/env bash
# First installation from a checkout of this branch. Needs root and cargo.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }

cargo build --locked --release
id paida >/dev/null 2>&1 || useradd --system --home-dir /var/lib/paida2 --shell /usr/sbin/nologin paida
install -d -o paida -g paida -m 750 /var/lib/paida2 /var/lib/paida2/data
install -d -o root -g paida -m 750 /etc/paida2
[[ -f /etc/paida2/paida.env ]] || install -o root -g paida -m 640 deploy/paida.env.example /etc/paida2/paida.env
install -m 755 target/release/paida /usr/local/bin/paida2
install -m 644 deploy/paida.service /etc/systemd/system/paida2.service
systemctl daemon-reload
echo "Installed. Edit /etc/paida2/paida.env, run admin-init or migrate, then: systemctl enable --now paida2"
