#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
command -v vespa >/dev/null 2>&1 || { echo "Install the Vespa CLI first: https://docs.vespa.ai/en/clients/vespa-cli.html" >&2; exit 1; }
curl --fail --silent --show-error http://127.0.0.1:19071/state/v1/health >/dev/null
vespa config set target local
vespa deploy --wait 300 "$ROOT/deploy/vespa-main-search"
