#!/usr/bin/env bash
set -euo pipefail
project_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
if [ -x "$project_root/.tools/go/bin/go" ]; then
  export PATH="$project_root/.tools/go/bin:$PATH"
fi
if ! command -v go >/dev/null 2>&1; then
  printf 'Go is missing. Install the release in go.mod or run scripts/install-go.sh.\n' >&2
  exit 127
fi
export GOCACHE="${GOCACHE:-$project_root/.cache/go-build}"
export GOPATH="${GOPATH:-$project_root/.cache/gopath}"
export GOTOOLCHAIN=local
cd "$project_root"
if [ "${1:-}" = --gofmt ]; then
  shift
  exec "$(go env GOROOT)/bin/gofmt" "$@"
fi
exec go "$@"
