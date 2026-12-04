#!/usr/bin/env bash
# Inspect prerequisites without installing tools or changing their configuration.
set -u

project_root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
if [ -x "$project_root/.tools/go/bin/go" ]; then
  PATH="$project_root/.tools/go/bin:$PATH"
fi
if [ -d "$project_root/.tools/platform/bin" ]; then
  PATH="$project_root/.tools/platform/bin:$PATH"
fi

mode=${1:---foundation}
if [ "$#" -gt 1 ]; then
  printf 'Usage: %s [--foundation|--all]\n' "$0" >&2
  exit 2
fi
case "$mode" in
  --foundation|--all) ;;
  -h|--help)
    printf 'Usage: %s [--foundation|--all]\n' "$0"
    printf '  --foundation  Require Git, Go, make, curl, and Python; report later tools.\n'
    printf '  --all         Also require Docker engine, kubectl, Helm, Ruby, Node, kind, Terraform, k6, AWS CLI, and GitHub CLI.\n'
    exit 0
    ;;
  *)
    printf 'Unknown mode: %s\nUsage: %s [--foundation|--all]\n' "$mode" "$0" >&2
    exit 2
    ;;
esac

cpu_count=$(getconf _NPROCESSORS_ONLN 2>/dev/null || getconf NPROCESSORS_ONLN 2>/dev/null || true)
memory_bytes=unknown
if [ "$(uname -s)" = Darwin ]; then
  detected_memory=$(sysctl -n hw.memsize 2>/dev/null || true)
  if [ -n "$detected_memory" ]; then
    memory_bytes=$detected_memory
  fi
elif [ -r /proc/meminfo ]; then
  detected_memory=$(awk '/^MemTotal:/ { printf "%.0f", $2 * 1024; exit }' /proc/meminfo)
  if [ -n "$detected_memory" ]; then
    memory_bytes=$detected_memory
  fi
fi

printf 'Helmsman prerequisite check: %s\n' "$mode"
printf 'OS: %s\nArchitecture: %s\nCPUs: %s\nMemory bytes: %s\n' \
  "$(uname -s)" "$(uname -m)" "${cpu_count:-unknown}" "$memory_bytes"
printf 'Unavailable host details may be restricted by the execution environment.\n\n'

missing=0
check_tool() {
  local tool=$1
  local requirement=$2
  local version_output
  shift 2
  if ! command -v "$tool" >/dev/null 2>&1; then
    printf '%-10s MISSING (%s)\n' "$tool" "$requirement"
    if [ "$requirement" = required ]; then
      missing=$((missing + 1))
    fi
    return
  fi
  if version_output=$("$tool" "$@" 2>&1); then
    printf '%-10s %s (%s)\n' "$tool" "${version_output%%$'\n'*}" "$requirement"
  else
    # Version errors can include endpoint/configuration details; do not echo them.
    printf '%-10s VERSION CHECK FAILED (%s)\n' "$tool" "$requirement"
    if [ "$requirement" = required ]; then
      missing=$((missing + 1))
    fi
  fi
}

check_tool git required --version
check_tool go required version
check_tool make required --version
check_tool curl required --version
check_tool python3 required --version

platform_requirement=optional
if [ "$mode" = --all ]; then
  platform_requirement=required
fi
check_tool docker "$platform_requirement" --version
check_tool kubectl "$platform_requirement" version --client=true
check_tool helm "$platform_requirement" version --short
check_tool ruby "$platform_requirement" --version
check_tool node "$platform_requirement" --version
check_tool kind "$platform_requirement" version
check_tool terraform "$platform_requirement" version
check_tool k6 "$platform_requirement" version
check_tool aws "$platform_requirement" --version
check_tool gh "$platform_requirement" --version

# The CLI being installed does not establish that a container engine is running.
# Bound this check so a stale or remote Docker context cannot hang the report.
if command -v docker >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then
  if python3 - <<'PY'
import subprocess
import sys

try:
    result = subprocess.run(
        ["docker", "info", "--format", "{{.ServerVersion}}"],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
except (OSError, subprocess.TimeoutExpired):
    sys.exit(1)
if result.returncode != 0 or not result.stdout.strip():
    sys.exit(1)
print("Docker engine: available (server " + result.stdout.strip() + ")")
PY
  then
    :
  else
    printf 'Docker engine: UNAVAILABLE (%s)\n' "$platform_requirement"
    if [ "$platform_requirement" = required ]; then
      missing=$((missing + 1))
    fi
  fi
else
  printf 'Docker engine: NOT CHECKED (Docker CLI and Python required for bounded check)\n'
fi

printf '\n'
if [ "$missing" -gt 0 ]; then
  printf 'FAIL: %s required prerequisite check(s) did not pass.\n' "$missing"
  exit 1
fi
printf 'PASS: required prerequisites for %s are available.\n' "$mode"
