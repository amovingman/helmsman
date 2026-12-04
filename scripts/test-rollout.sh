#!/usr/bin/env bash
set -euo pipefail
project_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PATH="$project_root/.tools/platform/bin:$PATH"
exec python3 "$project_root/scripts/test-rollout.py" "$@"
