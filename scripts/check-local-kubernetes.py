#!/usr/bin/env python3
"""Run the local Kubernetes completion gate and save only credential-free evidence."""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid


ROOT = Path(__file__).resolve().parent.parent


def now():
    return datetime.now(timezone.utc).isoformat()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--skip-up", action="store_true", help="Use the already-owned, running local cluster")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        parser.error("Use a fresh evidence directory")
    output.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ)
    environment["PATH"] = str(ROOT / ".tools/platform/bin") + os.pathsep + environment.get("PATH", "")
    environment["KUBECONFIG"] = str(ROOT / ".cache/helmsman-kubeconfig")
    helper_spec = importlib.util.spec_from_file_location("helmsman_local_cluster", ROOT / "scripts/local-cluster.py")
    cluster_helper = importlib.util.module_from_spec(helper_spec)
    helper_spec.loader.exec_module(cluster_helper)
    commands = []
    result = {"status": "failed", "startedAt": now(), "scope": "one local kind checkpoint and one gateway image-rollout trial"}

    def run(command, label, timeout=180, capture=False):
        if command[0] == "kubectl":
            command = [command[0], "--kubeconfig", environment["KUBECONFIG"], "--context", "kind-helmsman", *command[1:]]
        elif command[0] == "helm":
            command = [*command, "--kubeconfig", environment["KUBECONFIG"], "--kube-context", "kind-helmsman"]
        entry = {"command": command, "startedAt": now()}
        commands.append(entry)
        completed = subprocess.run(command, cwd=ROOT, env=environment, text=True, capture_output=True, timeout=timeout)
        entry.update(completedAt=now(), exitCode=completed.returncode)
        # No command prints or receives a credential through its arguments.
        text = completed.stdout + completed.stderr
        for key in ["DEMO_PASSWORD", "AUTH_SIGNING_KEY"]:
            if environment.get(key):
                text = text.replace(environment[key], "[REDACTED]")
        (output / (label + ".txt")).write_text(text)
        if completed.returncode:
            raise RuntimeError(label + " failed; see its recorded output")
        return completed.stdout if capture else None

    def gateway_state():
        raw = json.loads(run(["kubectl", "get", "deployment/gateway", "-n", "helmsman", "-o", "json"], "gateway-observation-" + uuid.uuid4().hex[:6], capture=True))
        metadata, spec, status = raw["metadata"], raw["spec"], raw["status"]
        return {"generation": metadata["generation"], "revision": metadata["annotations"]["deployment.kubernetes.io/revision"],
                "checksum": spec["template"]["metadata"]["annotations"]["checksum/config"], "replicas": spec["replicas"],
                "readyReplicas": status.get("readyReplicas", 0), "updatedReplicas": status.get("updatedReplicas", 0),
                "observedGeneration": status.get("observedGeneration", 0), "image": spec["template"]["spec"]["containers"][0]["image"]}

    try:
        if not args.skip_up:
            run(["bash", "scripts/local-cluster.sh", "up"], "bootstrap", timeout=1500)
        run(["bash", "scripts/local-cluster.sh", "status"], "deployment-inventory")
        owner = cluster_helper.owned_cluster()
        namespace_owner = run(["kubectl", "get", "namespace/helmsman", "-o", "jsonpath={.metadata.labels.helmsman\\.dev/local-owner}"], "namespace-owner", capture=True)
        if namespace_owner != owner["runId"]:
            raise RuntimeError("Application namespace ownership mismatch")
        if run(["kubectl", "config", "current-context"], "context", capture=True).strip() != "kind-helmsman":
            raise RuntimeError("Expected the owned kind-helmsman context")
        credentials = json.loads((ROOT / ".cache/helmsman-local/credentials.json").read_text())
        environment["DEMO_PASSWORD"] = credentials["DEMO_PASSWORD"]
        environment["AUTH_SIGNING_KEY"] = credentials["AUTH_SIGNING_KEY"]
        images = json.loads((ROOT / ".cache/helmsman-local/images.json").read_text())
        cluster_helper.assert_build_inputs(images.get("buildInputs"))
        result["baselineBuildFingerprint"] = images["buildInputs"]["fingerprint"]
        (output / "images.json").write_text(json.dumps(images, indent=2) + "\n")
        result["sourceSha"] = run(["git", "rev-parse", "HEAD"], "source-sha", capture=True).strip()
        result["sourceDirty"] = bool(run(["git", "status", "--porcelain"], "source-status", capture=True).strip())
        run(["kubectl", "version", "-o", "json"], "kubernetes-version")
        run(["docker", "version"], "docker-version")
        before = gateway_state()
        config = json.loads(run(["kubectl", "get", "configmap/gateway", "-n", "helmsman", "-o", "json"], "gateway-config-before", capture=True))
        changed = "6s" if config["data"]["READ_HEADER_TIMEOUT"] != "6s" else "5s"
        run(["helm", "upgrade", "gateway", "charts/helmsman-service", "-n", "helmsman", "--reuse-values", "--set-string", "config.READ_HEADER_TIMEOUT=" + changed,
             "--wait", "--timeout", "180s"], "configmap-rollout", timeout=200)
        run(["kubectl", "rollout", "status", "deployment/gateway", "-n", "helmsman", "--timeout=60s"], "configmap-rollout-status", timeout=80)
        after = gateway_state()
        assert before["checksum"] != after["checksum"] and before["generation"] < after["generation"]
        assert after["observedGeneration"] >= after["generation"] and after["updatedReplicas"] == after["readyReplicas"] == after["replicas"]
        (output / "configmap-rollout.json").write_text(json.dumps({"before": before, "after": after, "changedReadHeaderTimeout": changed, "status": "passed"}, indent=2) + "\n")
        run(["python3", "scripts/verify-cluster.py", "--output", str(output / "functional")], "functional-verification", timeout=240)
        tag = "rollout-" + result["sourceSha"][:12] + "-" + uuid.uuid4().hex[:10]
        candidate = "helmsman/gateway:" + tag
        cluster_helper.assert_build_inputs(images["buildInputs"])
        run(["docker", "buildx", "build", "--platform", images["platform"], "--load", "--progress", "plain", "--file", "services/gateway/Dockerfile",
             "--tag", candidate, "--label", "org.opencontainers.image.revision=" + result["sourceSha"], "--label", "io.helmsman.rollout=" + tag, "."], "candidate-build", timeout=600)
        cluster_helper.assert_build_inputs(images["buildInputs"])
        run(["docker", "image", "inspect", candidate], "candidate-image")
        cluster_helper.owned_cluster()
        cluster_helper.assert_build_inputs(images["buildInputs"])
        run(["kind", "load", "docker-image", "--name", "helmsman", candidate], "candidate-load", timeout=180)
        cluster_helper.assert_build_inputs(images["buildInputs"])
        result["candidateImage"] = candidate
        result["candidateChange"] = "same application source; distinct OCI rollout label produces a different immutable image identity"
        run(["bash", "scripts/test-rollout.sh", "--image", candidate, "--output", str(output / "rollout")], "rollout-verification", timeout=300)
        result["status"] = "passed"
    except Exception as error:
        result["error"] = type(error).__name__ + ": " + str(error)
    finally:
        redacted = []
        for path in output.rglob("*"):
            if not path.is_file():
                continue
            value = path.read_text()
            safe = value
            for key in ["DEMO_PASSWORD", "AUTH_SIGNING_KEY"]:
                if environment.get(key):
                    safe = safe.replace(environment[key], "[REDACTED]")
            safe = re.sub(r"v1\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}", "[REDACTED_TOKEN]", safe)
            if safe != value:
                path.write_text(safe)
                redacted.append(str(path.relative_to(output)))
        if redacted:
            result.update(status="failed", error="Sensitive output was redacted", redactedFiles=redacted)
        result["completedAt"] = now()
        (output / "commands.json").write_text(json.dumps(commands, indent=2) + "\n")
        (output / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    if result["status"] != "passed":
        raise RuntimeError(result["error"])
    print("PASS: local Kubernetes checkpoint; see " + str(output / "result.json"))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        sys.exit(1)
