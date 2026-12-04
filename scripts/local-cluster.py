#!/usr/bin/env python3
"""Build and deploy Helmsman's owned kind cluster using a private kubeconfig."""
import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import uuid


ROOT = Path(__file__).resolve().parent.parent
SERVICES = ("auth", "users", "inventory", "notifications", "orders", "gateway")
STATE = ROOT / ".cache/helmsman-local"
KUBECONFIG = ROOT / ".cache/helmsman-kubeconfig"


def now():
    return datetime.now(timezone.utc).isoformat()


def rfc3339_timestamp(value):
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[Tt](\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?([Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value) if isinstance(value, str) else None
    if match is None:
        raise RuntimeError("Ownership timestamps must be timezone-aware RFC3339")
    # Docker emits nanoseconds; Python 3.9 accepts only microsecond precision.
    fraction = "." + match[3][:6].ljust(6, "0") if match[3] else ""
    offset = "+00:00" if match[4].upper() == "Z" else match[4]
    try:
        return datetime.fromisoformat(match[1] + "T" + match[2] + fraction + offset)
    except ValueError:
        raise RuntimeError("Ownership timestamps must be valid RFC3339") from None


def nanosecond_fraction(value):
    fraction = re.search(r"\.(\d+)", value)
    return int(fraction[1].ljust(9, "0")) if fraction else 0


def write_json(path, value, private=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    if private:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream)
    else:
        path.write_text(json.dumps(value, indent=2) + "\n")


def run(command, *, data=None, timeout=240, log=None, private=False):
    try:
        result = subprocess.run(command, cwd=ROOT, input=data, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        if log:
            log.parent.mkdir(parents=True, exist_ok=True)
            def captured(value):
                return value.decode(errors="replace") if isinstance(value, bytes) else (value or "")
            output = captured(error.stdout)[-32768:] + captured(error.stderr)[-32768:]
            log.write_text("Private command timed out\n" if private else output)
        raise RuntimeError(command[0] + " " + command[1] + " timed out after " + str(timeout) + "s") from None
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("Private command output omitted\n" if private else result.stdout + result.stderr)
    if result.returncode:
        detail = "" if private else ": " + result.stderr[-1600:]
        raise RuntimeError(command[0] + " " + command[1] + " failed" + detail)
    return result.stdout


@contextmanager
def operation_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    # flock is released by the kernel even if the process is interrupted.
    with (STATE / ".operation.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another local cluster operation is already running") from None
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def kube(*args, **kwargs):
    return run(["kubectl", "--kubeconfig", str(KUBECONFIG), "--context", "kind-helmsman", *args], **kwargs)


def engine_id():
    return run(["docker", "info", "--format", "{{.ID}}"]).strip()


def inspect_node():
    return json.loads(run(["docker", "inspect", "--format", "{{json .}}", "helmsman-control-plane"]))


def record_created_node(owner):
    if owner["engineId"] != engine_id():
        raise RuntimeError("Docker engine differs from the Helmsman ownership record")
    node = inspect_node()
    created = rfc3339_timestamp(node["Created"])
    pending = rfc3339_timestamp(owner["createdAt"])
    # Truncation must not hide an older instant inside the same microsecond.
    older = created < pending or (created == pending and nanosecond_fraction(node["Created"]) < nanosecond_fraction(owner["createdAt"]))
    labels = (node.get("Config") or {}).get("Labels") or {}
    if (owner.get("name") != "helmsman" or node.get("Name") != "/helmsman-control-plane"
            or not re.fullmatch(r"[a-f0-9]{64}", node.get("Id", ""))
            or labels.get("io.x-k8s.kind.cluster") != "helmsman"
            or created.tzinfo is None or pending.tzinfo is None or older):
        raise RuntimeError("Pending creation cannot adopt an unrelated cluster node")
    owner["nodeId"] = node["Id"]
    owner["creationPending"] = False
    write_json(STATE / "owner.json", owner)
    return owner


def owned_cluster():
    path = STATE / "owner.json"
    if not path.exists():
        raise RuntimeError("No Helmsman ownership record; refusing to adopt or delete an existing cluster")
    owner = json.loads(path.read_text())
    if owner["engineId"] != engine_id():
        raise RuntimeError("Docker engine differs from the Helmsman ownership record")
    if not owner.get("nodeId"):
        return record_created_node(owner)
    node = inspect_node()
    labels = (node.get("Config") or {}).get("Labels") or {}
    if node.get("Id") != owner["nodeId"] or node.get("Name") != "/helmsman-control-plane" or labels.get("io.x-k8s.kind.cluster") != "helmsman":
        raise RuntimeError("Cluster node differs from the Helmsman ownership record")
    return owner


def create(logs):
    existing = run(["kind", "get", "clusters"]).splitlines()
    if "helmsman" in existing:
        owned_cluster()
        if not KUBECONFIG.exists():
            run(["kind", "export", "kubeconfig", "--name", "helmsman", "--kubeconfig", str(KUBECONFIG)])
            KUBECONFIG.chmod(0o600)
        return
    if KUBECONFIG.exists() and not (STATE / "owner.json").exists():
        raise RuntimeError("An unowned project kubeconfig exists; refusing to overwrite it")
    previous = STATE / "owner.json"
    current_engine = engine_id()
    if previous.exists() and json.loads(previous.read_text())["engineId"] != current_engine:
        raise RuntimeError("Docker engine differs from the Helmsman ownership record")
    owner = {"name": "helmsman", "runId": uuid.uuid4().hex, "engineId": current_engine, "createdAt": now(), "creationPending": True}
    write_json(STATE / "owner.json", owner)
    # https://kind.sigs.k8s.io/docs/user/quick-start/#creating-a-cluster
    completed = False
    try:
        run(["kind", "create", "cluster", "--name", "helmsman", "--config", "deploy/platform/local/kind.yaml",
             "--kubeconfig", str(KUBECONFIG), "--wait", "180s"], timeout=420, log=logs / "kind-create.txt")
        completed = True
    finally:
        # kind can leave a node after a timeout or interrupt. Save only its
        # verified identity, preserving the original creation error otherwise.
        try:
            record_created_node(owner)
        except Exception:
            if completed:
                raise
    KUBECONFIG.chmod(0o600)


def build_inputs():
    paths = [ROOT / "go.mod", ROOT / ".dockerignore", ROOT / "containers/base-images.json"]
    if (ROOT / "go.sum").exists():
        paths.append(ROOT / "go.sum")
    paths.extend(ROOT / "services" / name / "Dockerfile" for name in SERVICES)
    for folder in [ROOT / "internal", ROOT / "services"]:
        paths.extend(path for path in folder.rglob("*.go") if not path.name.endswith("_test.go"))
    files = {path.relative_to(ROOT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(paths)}
    return {"revision": run(["git", "rev-parse", "HEAD"]).strip(), "files": files,
            "fingerprint": hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()}


def assert_build_inputs(expected):
    if not expected or build_inputs() != expected:
        raise RuntimeError("Build inputs changed; rebuild the complete image set before loading or deploying")


def build_images(logs):
    owned_cluster()
    architecture = run(["docker", "info", "--format", "{{.Architecture}}"]).strip()
    platform = {"aarch64": "linux/arm64", "arm64": "linux/arm64", "x86_64": "linux/amd64", "amd64": "linux/amd64"}.get(architecture)
    if platform is None:
        raise RuntimeError("Unsupported Docker engine architecture")
    inputs = build_inputs()
    revision = inputs["revision"]
    tag = "local-" + revision[:12] + "-" + inputs["fingerprint"][:12]
    images = []
    for service in SERVICES:
        assert_build_inputs(inputs)
        reference = "helmsman/" + service + ":" + tag
        command = ["docker", "buildx", "build", "--platform", platform, "--load", "--progress", "plain", "--file", "services/" + service + "/Dockerfile",
                   "--tag", reference, "--label", "org.opencontainers.image.revision=" + revision, "."]
        print("Building " + reference, flush=True)
        run(command, timeout=600, log=logs / ("build-" + service + ".txt"))
        assert_build_inputs(inputs)
        inspection = json.loads(run(["docker", "image", "inspect", reference]))[0]
        if inspection["Os"] != "linux" or inspection["Architecture"] != platform.split("/")[1]:
            raise RuntimeError("Built image platform mismatch")
        images.append({"service": service, "reference": reference, "id": inspection["Id"], "architecture": inspection["Architecture"], "command": command})
        assert_build_inputs(inputs)
    result = {"revision": revision, "dirty": bool(run(["git", "status", "--porcelain"]).strip()), "platform": platform,
              "tag": tag, "builtAt": now(), "buildInputs": inputs, "images": images}
    # https://kind.sigs.k8s.io/docs/user/quick-start/#loading-an-image-into-your-cluster
    owned_cluster()
    assert_build_inputs(inputs)
    run(["kind", "load", "docker-image", "--name", "helmsman", *[item["reference"] for item in images]], timeout=420, log=logs / "kind-load.txt")
    assert_build_inputs(inputs)
    write_json(STATE / "images.json", result)
    return result


def deploy(logs, images):
    owner = owned_cluster()
    assert_build_inputs(images.get("buildInputs"))
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "helmsman", "labels": {"helmsman.dev/local-owner": owner["runId"]}}}
    found = kube("get", "namespace", "helmsman", "--ignore-not-found", "-o", "json")
    if found.strip():
        labels = json.loads(found).get("metadata", {}).get("labels", {})
        if labels.get("helmsman.dev/local-owner") != owner["runId"]:
            raise RuntimeError("Application namespace ownership mismatch")
    else:
        # create, rather than apply, also refuses a racing unrelated namespace.
        kube("create", "-f", "-", data=json.dumps(namespace))
    existing = json.loads(kube("get", "deployments", "-n", "helmsman", "-o", "json"))
    if any(item.get("metadata", {}).get("annotations", {}).get("argocd.argoproj.io/tracking-id") for item in existing.get("items", [])):
        raise RuntimeError("ArgoCD owns application desired state; change Git instead of running Helm deploy")
    credential_file = STATE / "credentials.json"
    if credential_file.exists():
        credentials = json.loads(credential_file.read_text())
    else:
        credentials = {"AUTH_SIGNING_KEY": secrets.token_hex(32), "DEMO_PASSWORD": secrets.token_urlsafe(24)}
        write_json(credential_file, credentials, private=True)
    secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "helmsman-auth", "namespace": "helmsman"}, "type": "Opaque", "stringData": credentials}
    kube("apply", "--server-side", "--field-manager=helmsman-local", "-f", "-", data=json.dumps(secret), private=True)
    for service in SERVICES:
        assert_build_inputs(images["buildInputs"])
        print("Deploying " + service, flush=True)
        run(["helm", "upgrade", "--install", service, "charts/helmsman-service", "--namespace", "helmsman", "--kubeconfig", str(KUBECONFIG), "--kube-context", "kind-helmsman",
             "--values", "deploy/" + service + "/values.yaml", "--set-string", "image.tag=" + images["tag"], "--wait", "--timeout", "180s"], log=logs / ("helm-" + service + ".txt"))
    assert_build_inputs(images["buildInputs"])
    kube("apply", "-f", "deploy/platform/local/traefik.yaml", log=logs / "traefik-apply.txt")
    kube("apply", "-k", "deploy/platform/local/metrics-server", log=logs / "metrics-apply.txt")
    for namespace, deployment in [("helmsman-platform", "traefik"), ("kube-system", "metrics-server")]:
        kube("rollout", "status", "deployment/" + deployment, "-n", namespace, "--timeout=180s", log=logs / (deployment + "-ready.txt"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["up", "build-images", "deploy", "status", "down"])
    args = parser.parse_args()
    os.environ["PATH"] = str(ROOT / ".tools/platform/bin") + os.pathsep + os.environ.get("PATH", "")
    os.environ["KUBECONFIG"] = str(KUBECONFIG)
    STATE.mkdir(parents=True, exist_ok=True)
    logs = STATE / "runs" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6])
    logs.mkdir(parents=True)
    result = {"command": args.command, "startedAt": now(), "status": "failed"}
    lock = operation_lock() if args.command != "status" else nullcontext()
    try:
        with lock:
            execute(args.command, logs)
        result["status"] = "passed"
    except Exception as error:
        result["error"] = str(error)
        raise
    finally:
        result["completedAt"] = now()
        write_json(logs / "result.json", result)
    print("PASS: local cluster " + args.command)


def execute(command, logs):
    if command == "up":
        create(logs)
        deploy(logs, build_images(logs))
    elif command == "build-images":
        build_images(logs)
    elif command == "deploy":
        deploy(logs, json.loads((STATE / "images.json").read_text()))
    elif command == "status":
        owned_cluster()
        print(kube("get", "deployments", "-n", "helmsman", "-l", "app.kubernetes.io/part-of=helmsman", "-o", "wide"))
    else:
        owned_cluster()
        if (ROOT / ".cache/helmsman-gitops/fixture.json").exists():
            raise RuntimeError("Stop the owned Git fixture before deleting its kind cluster")
        run(["kind", "delete", "cluster", "--name", "helmsman", "--kubeconfig", str(KUBECONFIG)], timeout=180, log=logs / "kind-delete.txt")
        (STATE / "owner.json").unlink()
        KUBECONFIG.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print("Local cluster operation failed: " + str(error), file=sys.stderr)
        sys.exit(1)
