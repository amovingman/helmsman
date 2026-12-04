#!/usr/bin/env bash
# Install the module's selected compiler locally, after checksum verification.
set -euo pipefail
project_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
go_version=$(awk '$1 == "go" { print $2; exit }' "$project_root/go.mod")
if [ -z "$go_version" ]; then
  printf 'No Go version selected in go.mod.\n' >&2
  exit 1
fi
case "$(uname -s)" in
  Darwin) target_os=darwin ;;
  Linux) target_os=linux ;;
  *) printf 'Unsupported OS; use https://go.dev/dl/ directly.\n' >&2; exit 1 ;;
esac
case "$(uname -m)" in
  arm64|aarch64) target_arch=arm64 ;;
  x86_64|amd64) target_arch=amd64 ;;
  *) printf 'Unsupported CPU; use https://go.dev/dl/ directly.\n' >&2; exit 1 ;;
esac
if [ -e "$project_root/.tools/go" ]; then
  printf 'Refusing to overwrite .tools/go; inspect the existing installation first.\n' >&2
  exit 1
fi
mkdir -p "$project_root/.tools"
install_dir=$(mktemp -d "$project_root/.tools/go-install.XXXXXX")
trap 'rm -rf "$install_dir"' EXIT
curl --fail --location --silent --show-error --connect-timeout 10 --max-time 120 \
  'https://go.dev/dl/?mode=json&include=all' -o "$install_dir/releases.json"
python3 - "$install_dir/releases.json" "$go_version" "$target_os" "$target_arch" > "$install_dir/archive.txt" <<'PY'
import json
import re
import sys

metadata, version, system, architecture = sys.argv[1:]
with open(metadata, encoding="utf-8") as stream:
    releases = json.load(stream)
release = next((r for r in releases if r["version"] == "go" + version), None)
if not release:
    sys.exit("Selected Go release is absent from official metadata")
archive = next((f for f in release["files"] if f["os"] == system and f["arch"] == architecture and f["kind"] == "archive"), None)
if not archive or archive["filename"] != f"go{version}.{system}-{architecture}.tar.gz":
    sys.exit("Matching archive unavailable")
if not re.fullmatch(r"[a-f0-9]{64}", archive["sha256"]):
    sys.exit("Missing official archive checksum")
print(archive["filename"])
print(archive["sha256"])
PY
archive_name=$(sed -n '1p' "$install_dir/archive.txt")
archive_sha=$(sed -n '2p' "$install_dir/archive.txt")
curl --fail --location --silent --show-error --connect-timeout 10 --max-time 180 \
  "https://dl.google.com/go/$archive_name" -o "$install_dir/go.tar.gz"
python3 - "$install_dir/go.tar.gz" "$archive_sha" <<'PY'
import hashlib
import sys

digest = hashlib.sha256()
with open(sys.argv[1], "rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
if digest.hexdigest() != sys.argv[2]:
    sys.exit("Archive checksum mismatch; refusing extraction")
print("Official archive SHA-256 verified")
PY
tar -xzf "$install_dir/go.tar.gz" -C "$install_dir"
mv "$install_dir/go" "$project_root/.tools/go"
"$project_root/.tools/go/bin/go" version
