#!/usr/bin/env python3
"""Run the owned local ArgoCD checkpoint through an isolated real Git remote.

Retains the running fixture for inspection. Stop it before deleting kind.
Never pushes the real checkout or copies credentials into evidence.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".cache/helmsman-gitops"
SPEC = importlib.util.spec_from_file_location("gitops_bootstrap", ROOT / "scripts/bootstrap-argocd.py")
BOOT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BOOT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        parser.error("Use a fresh evidence directory")
    output.mkdir(parents=True, exist_ok=True)
    os.environ["PATH"] = str(ROOT / ".tools/platform/bin") + os.pathsep + os.environ.get("PATH", "")
    os.environ["KUBECONFIG"] = str(BOOT.LOCAL.KUBECONFIG)
    environment = dict(os.environ)
    commands = []
    result = {"status": "failed", "startedAt": BOOT.now(), "scope": "local real-Git polling, drift repair and scoped pruning; not registry publication or delivery/capacity benchmarks"}

    def run(command, label, timeout=180):
        entry = {"command": command, "startedAt": BOOT.now()}
        commands.append(entry)
        try:
            completed = subprocess.run(command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            def decoded(value):
                return value.decode(errors="replace") if isinstance(value, bytes) else value or ""
            completed = subprocess.CompletedProcess(command, 124, decoded(error.stdout), decoded(error.stderr) + "\nTimed out after " + str(timeout) + "s\n")
        entry.update(completedAt=BOOT.now(), exitCode=completed.returncode)
        text = completed.stdout + completed.stderr
        for key in ("DEMO_PASSWORD", "AUTH_SIGNING_KEY"):
            if environment.get(key):
                text = text.replace(environment[key], "[REDACTED]")
        (output / (label + ".txt")).write_text(text)
        BOOT.require(completed.returncode == 0, label + " failed; see recorded output")
        return completed.stdout

    try:
        BOOT.require(not (STATE / "fixture.json").exists(), "Stop the existing owned fixture before starting a fresh checkpoint")
        if (STATE / "active.json").exists():
            active = json.loads((STATE / "active.json").read_text())
            BOOT.require(active["repoURL"] != BOOT.GITHUB_REPO, "GitHub is active; use a fresh owned cluster for destructive fixture checks")
        if not (BOOT.LOCAL.STATE / "owner.json").exists():
            run(["bash", "scripts/local-cluster.sh", "up"], "local-bootstrap", 1500)
        BOOT.LOCAL.owned_cluster()
        run(["bash", "scripts/bootstrap-argocd.sh", "install", "--output", str(output / "bootstrap-install")], "argocd-install", 900)
        run(["bash", "scripts/bootstrap-argocd.sh", "images", "--output", str(output / "bootstrap-images")], "source-images", 1500)
        images = json.loads((STATE / "images.json").read_text())
        result["sourceSha"] = run(["git", "rev-parse", "HEAD"], "source-sha").strip()
        result["sourceDirty"] = bool(run(["git", "status", "--porcelain"], "source-status").strip())
        result["images"] = images
        source = STATE / ("source-" + uuid.uuid4().hex)
        source.mkdir(parents=True)
        files = {}
        for tree in ("charts", "deploy"):
            for path in sorted((ROOT / tree).rglob("*")):
                BOOT.require(not path.is_symlink(), "Candidate manifests must not contain links")
                if path.is_file():
                    relative = path.relative_to(ROOT)
                    files[str(relative)] = hashlib.sha256(path.read_bytes()).hexdigest()
                    target = source / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, target)
        result["candidateFiles"] = files
        run(["git", "-C", str(source), "init", "--initial-branch=main"], "snapshot-init")
        for name, value in (("user.name", "Helmsman local test"), ("user.email", "helmsman-test@example.invalid"), ("commit.gpgsign", "false")):
            run(["git", "-C", str(source), "config", name, value], "snapshot-config-" + name.replace(".", "-"))
        run(["git", "-C", str(source), "add", "charts", "deploy"], "snapshot-add")
        run(["git", "-C", str(source), "commit", "-m", "Candidate ArgoCD checkpoint"], "snapshot-commit")
        run(["python3", "scripts/gitops-fixture.py", "start", "--source", str(source)], "fixture-start", 900)
        run(["bash", "scripts/bootstrap-argocd.sh", "activate", "--repo-url", "http://helmsman-git.helmsman-git.svc.cluster.local/helmsman.git", "--output", str(output / "bootstrap-activate")], "fixture-activate")
        run(["python3", "scripts/test-gitops.py", "--repo", str(source), "--output", str(output / "reconciliation")], "reconciliation-test", 2100)
        credentials = json.loads((BOOT.LOCAL.STATE / "credentials.json").read_text())
        environment.update({key: credentials[key] for key in ("DEMO_PASSWORD", "AUTH_SIGNING_KEY")})
        run(["python3", "scripts/verify-cluster.py", "--output", str(output / "functional")], "six-service-flow", 300)
        for tree in ("charts", "deploy"):
            current = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in (ROOT / tree).rglob("*") if path.is_file()}
            BOOT.require(current == {name: digest for name, digest in files.items() if name.startswith(tree + "/")}, "Candidate manifests changed during verification; rerun the checkpoint")
        BOOT.require(BOOT.LOCAL.build_inputs()["fingerprint"] == images["sourceFingerprint"], "Application build inputs changed during verification; rerun the checkpoint")
        result["status"] = "passed"
    except Exception as error:
        result["error"] = type(error).__name__ + ": " + str(error)
    finally:
        for path in output.rglob("*"):
            if not path.is_file():
                continue
            text = path.read_text()
            safe = text
            for key in ("DEMO_PASSWORD", "AUTH_SIGNING_KEY"):
                if environment.get(key):
                    safe = safe.replace(environment[key], "[REDACTED]")
            safe = re.sub(r"v1\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}", "[REDACTED_TOKEN]", safe)
            if safe != text:
                path.write_text(safe)
                result.update(status="failed", error="Sensitive output was redacted; inspect evidence before publication")
        result["completedAt"] = BOOT.now()
        (output / "commands.json").write_text(json.dumps(commands, indent=2) + "\n")
        (output / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    if result["status"] != "passed":
        raise RuntimeError(result["error"])
    print("PASS: ArgoCD checkpoint; see " + str(output / "result.json"))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        sys.exit(1)
