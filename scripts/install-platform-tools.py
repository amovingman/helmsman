#!/usr/bin/env python3
"""Install checksum-pinned project-local Kubernetes tools, without system changes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tarfile
import zipfile


ROOT = Path(__file__).resolve().parent.parent


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", default="helm,kubectl,kind,k6", help="Comma-separated tools to install")
    parser.add_argument("--via-docker", action="store_true", help="Download via curl in the pinned Go image when host DNS is unavailable")
    args = parser.parse_args()
    lock = json.loads((ROOT / "containers/platform-tools.json").read_text())
    system = platform.system().lower()
    architecture = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64", "amd64": "amd64"}.get(platform.machine())
    selected = lock["platforms"].get(system + "-" + str(architecture))
    if selected is None:
        parser.error("This lock supports Darwin ARM64 and Linux AMD64; add verified upstream checksums for another platform")
    names = args.tools.split(",")
    if not names or any(name not in selected for name in names):
        parser.error("Choose helm,kubectl,kind,k6")
    cache = ROOT / ".tools/platform/downloads"
    binaries = ROOT / ".tools/platform/bin"
    cache.mkdir(parents=True, exist_ok=True)
    binaries.mkdir(parents=True, exist_ok=True)
    for name in names:
        item = selected[name]
        archive = cache / item["archive"]
        if not archive.exists() or sha256(archive.read_bytes()) != item["sha256"]:
            temporary = archive.with_suffix(archive.suffix + ".partial")
            try:
                if args.via_docker:
                    base = json.loads((ROOT / "containers/base-images.json").read_text())["go"]
                    command = ["docker", "run", "--rm", "--read-only", "--cap-drop", "ALL", "--user", "65532:65532", "--entrypoint", "/usr/bin/curl", base,
                               "-fsSL", "--connect-timeout", "10", "--max-time", "120", item["url"]]
                    with temporary.open("wb") as output:
                        subprocess.run(command, stdout=output, check=True, timeout=150)
                else:
                    subprocess.run(["curl", "-fsSL", "--retry", "2", "--connect-timeout", "10", "--max-time", "120", item["url"], "-o", str(temporary)], check=True, timeout=400)
                if sha256(temporary.read_bytes()) != item["sha256"]:
                    raise ValueError(name + " archive checksum mismatch")
                temporary.replace(archive)
            finally:
                temporary.unlink(missing_ok=True)
        if item["member"] is None:
            data = archive.read_bytes()
        elif archive.suffix == ".zip":
            with zipfile.ZipFile(archive) as stream:
                data = stream.read(item["member"])
        else:
            with tarfile.open(archive) as stream:
                data = stream.extractfile(item["member"]).read()
        target = binaries / name
        if target.exists() and target.read_bytes() != data:
            raise ValueError("Refusing to replace a different project-local binary: " + str(target))
        temporary = target.with_suffix(".partial")
        temporary.write_bytes(data)
        temporary.chmod(0o755)
        os.replace(temporary, target)
        print(name + " " + lock["versions"][name] + ": verified " + item["sha256"])


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print("Tool installation failed: " + str(error), file=sys.stderr)
        sys.exit(1)
