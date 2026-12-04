#!/usr/bin/env python3
"""Bootstrap ArgoCD Core and hand the six local releases to Git ownership."""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".cache/helmsman-gitops"
spec = importlib.util.spec_from_file_location("local_cluster", ROOT / "scripts/local-cluster.py")
LOCAL = importlib.util.module_from_spec(spec)
spec.loader.exec_module(LOCAL)
GITHUB_REPO = "ssh://git@ssh.github.com:443/amovingman/Helmsman.git"


def now():
    return datetime.now(timezone.utc).isoformat()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def yaml_documents(path):
    raw = subprocess.check_output(["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load_stream(STDIN.read))"], input=path.read_text(), text=True)
    return json.loads(raw)


def ensure_namespace(path, owner):
    document = yaml_documents(path)[0]
    name = document["metadata"]["name"]
    raw = LOCAL.kube("get", "namespace", name, "--ignore-not-found", "-o", "json")
    if raw.strip():
        require(json.loads(raw)["metadata"].get("labels", {}).get("helmsman.dev/local-owner") == owner["runId"], "Namespace is not owned: " + name)
    else:
        document["metadata"].setdefault("labels", {})["helmsman.dev/local-owner"] = owner["runId"]
        LOCAL.kube("create", "-f", "-", data=json.dumps(document))


def require_application_namespace(owner):
    namespace = json.loads(LOCAL.kube("get", "namespace", "helmsman", "-o", "json"))
    require(namespace["metadata"].get("labels", {}).get("helmsman.dev/local-owner") == owner["runId"], "Application namespace ownership mismatch")


def safe_diagnostic_text(value):
    text = str(value)
    for key in ("DEMO_PASSWORD", "AUTH_SIGNING_KEY"):
        if os.environ.get(key):
            text = text.replace(os.environ[key], "[REDACTED]")
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[REDACTED]@", text)
    return re.sub(r"v1\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}", "[REDACTED_TOKEN]", text)


def container_status_template(field):
    return ('{{range .status.' + field + '}}'
            '{{printf "CONTAINER name=%v ready=%v restarts=%v image=%v imageID=%v\\n" .name .ready .restartCount .image .imageID}}'
            '{{with .state.waiting}}{{printf "WAITING reason=%v message=%q\\n" .reason .message}}{{end}}'
            '{{with .state.terminated}}{{printf "TERMINATED reason=%v exitCode=%v message=%q\\n" .reason .exitCode .message}}{{end}}'
            '{{with .lastState.terminated}}{{printf "PREVIOUS_TERMINATION reason=%v exitCode=%v message=%q\\n" .reason .exitCode .message}}{{end}}'
            '{{end}}')


# Go templates project only these fields: never dump pod specs, env, logs,
# Secrets or ConfigMaps. https://kubernetes.io/docs/reference/kubectl/generated/kubectl_get/
POD_DIAGNOSTIC_TEMPLATE = (
    '{{range .items}}{{printf "POD name=%v uid=%v node=%v phase=%v reason=%v message=%q\\n" .metadata.name .metadata.uid .spec.nodeName .status.phase .status.reason .status.message}}'
    '{{range .spec.initContainers}}{{printf "INIT_IMAGE name=%v image=%v\\n" .name .image}}{{end}}'
    '{{range .spec.containers}}{{printf "IMAGE name=%v image=%v\\n" .name .image}}{{end}}'
    '{{range .status.conditions}}{{printf "CONDITION type=%v status=%v reason=%v message=%q\\n" .type .status .reason .message}}{{end}}'
    + container_status_template("initContainerStatuses") + container_status_template("containerStatuses") + '{{end}}')
EVENT_DIAGNOSTIC_TEMPLATE = (
    '{{range .items}}{{if or (eq .involvedObject.kind "Pod") (eq .involvedObject.kind "Deployment") (eq .involvedObject.kind "ReplicaSet") (eq .involvedObject.kind "StatefulSet")}}'
    '{{printf "EVENT at=%v type=%v kind=%v name=%v reason=%v count=%v message=%q\\n" .lastTimestamp .type .involvedObject.kind .involvedObject.name .reason .count .message}}{{end}}{{end}}')
CRD_DIAGNOSTIC_TEMPLATE = (
    '{{printf "CRD name=%v\\n" .metadata.name}}{{range .status.conditions}}'
    '{{printf "CONDITION type=%v status=%v reason=%v message=%q\\n" .type .status .reason .message}}{{end}}')


def capture_install_diagnostics(logs, expected_owner):
    result = {"status": "skipped", "capturedAt": now(), "namespace": "argocd", "files": [], "errors": []}
    try:
        require(expected_owner is not None, "No verified installation owner; diagnostic reads skipped")
        owner = LOCAL.owned_cluster()
        require(all(owner.get(key) == expected_owner.get(key) for key in ("runId", "engineId", "nodeId")), "Installation cluster identity changed; diagnostic reads skipped")
        label = LOCAL.kube("get", "namespace", "argocd", "-o", r"jsonpath={.metadata.labels.helmsman\.dev/local-owner}", "--request-timeout=10s", timeout=20)
        require(label.strip() == owner["runId"], "ArgoCD namespace ownership mismatch; diagnostic reads skipped")
    except Exception as error:
        result["errors"].append(safe_diagnostic_text(error))
        return result
    destination = logs / "diagnostics"
    destination.mkdir(parents=True, exist_ok=True)
    queries = [("pods", ["pods", "-n", "argocd"], POD_DIAGNOSTIC_TEMPLATE),
               ("events", ["events", "-n", "argocd", "--sort-by=.metadata.creationTimestamp"], EVENT_DIAGNOSTIC_TEMPLATE)]
    queries.extend((name, ["crd", name + ".argoproj.io"], CRD_DIAGNOSTIC_TEMPLATE) for name in ("applications", "appprojects"))
    for name, arguments, template in queries:
        try:
            text = LOCAL.kube("get", *arguments, "-o", "go-template=" + template, "--request-timeout=10s", timeout=20)
            safe = "\n".join(safe_diagnostic_text(text).splitlines()[-200:])
            safe = safe.encode()[-32760:].decode(errors="replace")
            relative = "diagnostics/" + name + ".txt"
            (logs / relative).write_text(safe + "\n" if safe else "No matching diagnostic records\n")
            result["files"].append(relative)
        except Exception as error:
            result["errors"].append(name + ": " + safe_diagnostic_text(error))
    result["status"] = "captured" if not result["errors"] else "partial"
    return result


def install_step(logs, progress, stage, *args, **kwargs):
    progress["stage"] = stage
    LOCAL.write_json(logs / "progress.json", {"stage": stage, "at": now(), "log": str(kwargs["log"]) if kwargs.get("log") else None})
    return LOCAL.kube(*args, **kwargs)


def wait_for_crd(name, logs):
    require(name in {"applications.argoproj.io", "appprojects.argoproj.io"}, "Unsupported ArgoCD CRD")
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / (name + "-established.txt")
    deadline = time.monotonic() + 120
    while True:
        remaining = deadline - time.monotonic()
        require(remaining > 0, "CRD " + name + " did not become Established within 120s; see " + str(path))
        try:
            # A newly-created CRD may have null/absent conditions. Template
            # range yields no rows until status exists, without accessor errors.
            raw = LOCAL.kube("get", "crd", name, "-o", "go-template=" + CRD_DIAGNOSTIC_TEMPLATE,
                             "--request-timeout=" + str(min(10, remaining)) + "s", timeout=min(20, remaining))
        except Exception as error:
            with path.open("a") as stream:
                stream.write(now() + " API_ERROR " + safe_diagnostic_text(error) + "\n")
            raise  # API/authentication/network failures are never retried.
        with path.open("a") as stream:
            stream.write(now() + "\n" + safe_diagnostic_text(raw)[:32760] + "\n")
        require(time.monotonic() <= deadline, "CRD " + name + " did not become Established within 120s; see " + str(path))
        if re.search(r"(?m)^CONDITION type=Established status=True(?:\s|$)", raw):
            return
        remaining = deadline - time.monotonic()
        require(remaining > 0, "CRD " + name + " did not become Established within 120s; see " + str(path))
        time.sleep(min(1, remaining))


def install(logs):
    progress = {"stage": "ownership-preflight", "owner": None}
    result = {"command": "install", "startedAt": now(), "status": "failed"}
    try:
        owner = _install(logs, progress)
        result["status"] = "passed"
        return owner
    except Exception as error:
        result.update(error=safe_diagnostic_text(error), failedStage=progress["stage"])
        try:
            result["diagnostics"] = capture_install_diagnostics(logs, progress["owner"])
        except Exception as diagnostic_error:
            result["diagnostics"] = {"status": "failed", "error": safe_diagnostic_text(diagnostic_error)}
        print("ArgoCD install failed at " + progress["stage"] + "; evidence: " + str(logs / "result.json"), file=sys.stderr)
        raise
    finally:
        result["completedAt"] = now()
        try:
            LOCAL.write_json(logs / "result.json", result)
        except Exception as evidence_error:
            print("Could not save bootstrap result: " + safe_diagnostic_text(evidence_error), file=sys.stderr)


def _install(logs, progress):
    if not (LOCAL.STATE / "owner.json").exists():
        LOCAL.execute("up", logs / "local-bootstrap")
    owner = LOCAL.owned_cluster()
    progress["owner"] = owner
    require_application_namespace(owner)
    ensure_namespace(ROOT / "deploy/argocd/namespace.yaml", owner)
    # Refuse to redirect another installation's controller binding.
    raw = LOCAL.kube("get", "clusterrolebinding", "argocd-application-controller", "--ignore-not-found", "-o", "json")
    if raw.strip():
        require(all(subject.get("namespace") == "argocd" for subject in json.loads(raw).get("subjects", [])), "An unrelated ArgoCD controller binding already exists")
    # CRDs exceed client-side last-applied annotation limits; use server-side apply.
    install_step(logs, progress, "core-apply", "apply", "--server-side", "--field-manager=helmsman-gitops-bootstrap", "-k", "deploy/argocd/core", timeout=180, log=logs / "core-install.txt")
    for crd in ["applications.argoproj.io", "appprojects.argoproj.io"]:
        progress["stage"] = "crd/" + crd
        LOCAL.write_json(logs / "progress.json", {"stage": progress["stage"], "at": now(), "log": str(logs / (crd + "-established.txt"))})
        wait_for_crd(crd, logs)
    for kind, name in [("deployment", "argocd-redis"), ("deployment", "argocd-repo-server"), ("statefulset", "argocd-application-controller")]:
        install_step(logs, progress, kind + "/" + name, "rollout", "status", kind + "/" + name, "-n", "argocd", "--timeout=240s", timeout=260, log=logs / (name + "-ready.txt"))
    LOCAL.kube("apply", "-f", "deploy/platform/local/traefik.yaml", log=logs / "ingress-status-configuration.txt")
    install_step(logs, progress, "deployment/traefik", "rollout", "status", "deployment/traefik", "-n", "helmsman-platform", "--timeout=120s", timeout=140, log=logs / "traefik-ready.txt")
    guard = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "helmsman-untracked-guard", "namespace": "helmsman",
             "labels": {"helmsman.dev/local-owner": owner["runId"]}}, "data": {"purpose": "must survive application-scoped pruning"}}
    raw = LOCAL.kube("get", "configmap/helmsman-untracked-guard", "-n", "helmsman", "--ignore-not-found", "-o", "json")
    if raw.strip():
        require(json.loads(raw)["metadata"].get("labels", {}).get("helmsman.dev/local-owner") == owner["runId"], "Prune guard name is already owned elsewhere")
    else:
        LOCAL.kube("create", "-f", "-", data=json.dumps(guard))
    return owner


def config_digest(inspection):
    # Containerd-backed Docker returns a manifest ID; classic Docker returns
    # the image configuration ID. CRI status.id identifies the configuration.
    value = inspection.get("Descriptor", {}).get("annotations", {}).get("config.digest", inspection["Id"])
    require(re.fullmatch(r"sha256:[a-f0-9]{64}", value) is not None, "Invalid image configuration digest")
    return value


def native_architecture():
    native = LOCAL.run(["docker", "info", "--format", "{{.Architecture}}"]).strip()
    architecture = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64", "amd64": "amd64"}.get(native)
    require(architecture is not None, "Unsupported local image architecture")
    return architecture


def prepare_images(logs):
    owner = LOCAL.owned_cluster()
    inputs = LOCAL.build_inputs()
    architecture = native_architecture()
    tag = "gitops-" + architecture + "-" + inputs["fingerprint"][:12]
    images = []
    for service in LOCAL.SERVICES:
        LOCAL.assert_build_inputs(inputs)
        reference = "helmsman/" + service + ":" + tag
        try:
            inspection = json.loads(LOCAL.run(["docker", "image", "inspect", reference]))[0]
        except RuntimeError as error:
            if "No such image" not in str(error):
                raise
            command = ["docker", "buildx", "build", "--platform", "linux/" + architecture, "--load", "--provenance=false", "--progress", "plain",
                       "--file", "services/" + service + "/Dockerfile", "--tag", reference, "--label", "io.helmsman.gitops.inputs=" + inputs["fingerprint"], "."]
            LOCAL.run(command, timeout=600, log=logs / ("image-" + service + ".txt"))
            inspection = json.loads(LOCAL.run(["docker", "image", "inspect", reference]))[0]
        require(inspection["Os"] == "linux" and inspection["Architecture"] == architecture and
                inspection.get("Config", {}).get("Labels", {}).get("io.helmsman.gitops.inputs") == inputs["fingerprint"], "Refusing to overwrite/reuse an unverified local source tag")
        images.append({"service": service, "reference": reference, "id": inspection["Id"], "configDigest": config_digest(inspection), "architecture": architecture})
        LOCAL.assert_build_inputs(inputs)
    LOCAL.run(["kind", "load", "docker-image", "--name", "helmsman", *[item["reference"] for item in images]], timeout=420, log=logs / "gitops-images-load.txt")
    LOCAL.assert_build_inputs(inputs)
    result = {"verifiedAt": now(), "verificationGitSha": inputs["revision"], "sourceFingerprint": inputs["fingerprint"], "files": inputs["files"],
              "ownerRunId": owner["runId"], "engineId": owner["engineId"], "nodeId": owner["nodeId"],
              "imageArchitecture": architecture, "tag": tag, "images": images, "scope": "verified source-versioned native kind images; registry publication belongs to P3.2"}
    LOCAL.write_json(STATE / "images.json", result)
    return result


def verify_images(images, owner):
    require(all(images.get(key) == owner.get(owner_key) for key, owner_key in
                [("ownerRunId", "runId"), ("engineId", "engineId"), ("nodeId", "nodeId")]), "Image state belongs to a different cluster; run images again")
    current = LOCAL.build_inputs()
    require(images["sourceFingerprint"] == current["fingerprint"], "Image source changed; run images again")
    native = native_architecture()
    require(native == images["imageArchitecture"], "Image architecture differs from native engine")
    require({item["service"] for item in images["images"]} == set(LOCAL.SERVICES) and len(images["images"]) == 6, "Expected exactly six image records")
    tag = "gitops-" + native + "-" + current["fingerprint"][:12]
    for image in images["images"]:
        require(image["reference"] == "helmsman/" + image["service"] + ":" + tag, "Unexpected source-versioned image reference")
        actual = json.loads(LOCAL.run(["docker", "image", "inspect", image["reference"]]))[0]
        require(actual["Id"] == image["id"] and actual["Architecture"] == native and
                actual.get("Config", {}).get("Labels", {}).get("io.helmsman.gitops.inputs") == current["fingerprint"], "Docker image identity changed")
        loaded = json.loads(LOCAL.run(["docker", "exec", "helmsman-control-plane", "crictl", "inspecti", "-o", "json", image["reference"]]))
        require(config_digest(actual) == image["configDigest"] and loaded["status"]["id"] == image["configDigest"], "Kind node image identity differs")
    LOCAL.assert_build_inputs(current)


def activate(repo_url, revision, architecture, logs, image_mode="local", image_pull_secret=""):
    require(image_mode in {"local", "published"}, "Unsupported image mode")
    require(architecture in {"arm64", "amd64"}, "Unsupported activation architecture")
    require(len(image_pull_secret) <= 253 and re.fullmatch(r"(?:|[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*)", image_pull_secret) is not None,
            "Invalid image pull Secret name")
    require(not image_pull_secret or image_mode == "published", "Image pull Secret requires published image mode")
    owner = LOCAL.owned_cluster()
    require_application_namespace(owner)
    if image_mode == "local":
        images = json.loads((STATE / "images.json").read_text())
        verify_images(images, owner)
        require(architecture == images["imageArchitecture"], "Unexpected activation architecture")
        source_fingerprint = images["sourceFingerprint"]
    else:
        require(architecture == native_architecture(), "Published image architecture differs from native engine")
        current = LOCAL.build_inputs()
        LOCAL.assert_build_inputs(current)
        source_fingerprint = current["fingerprint"]
    fixture_url = "http://helmsman-git.helmsman-git.svc.cluster.local/helmsman.git"
    require(repo_url in {GITHUB_REPO, fixture_url}, "Only the declared GitHub repository or owned local fixture is supported")
    require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,127}", revision) is not None and ".." not in revision, "Invalid Git revision")
    projects = yaml_documents(ROOT / "deploy/argocd/projects.yaml")
    # During handoff, allow the existing fixture URL until all children move.
    for project in projects:
        project["spec"]["sourceRepos"] = [repo_url]
        if repo_url == GITHUB_REPO:
            project["spec"]["sourceRepos"].append(fixture_url)
        LOCAL.kube("apply", "-f", "-", data=json.dumps(project))
    root = yaml_documents(ROOT / "deploy/argocd/root.yaml")[0]
    root["spec"]["source"].update(repoURL=repo_url, targetRevision=revision)
    parameters = [{"name": "repoURL", "value": repo_url}, {"name": "targetRevision", "value": revision},
                  {"name": "imageArchitecture", "value": architecture},
                  {"name": "sourceFingerprint", "value": source_fingerprint}]
    if image_mode != "local":
        parameters.append({"name": "imageMode", "value": image_mode})
    if image_pull_secret:
        parameters.append({"name": "imagePullSecret", "value": image_pull_secret})
    root["spec"]["source"]["helm"] = {"parameters": parameters}
    LOCAL.kube("apply", "-f", "-", data=json.dumps(root), log=logs / "root-bootstrap.txt")
    LOCAL.write_json(STATE / "active.json", {"repoURL": repo_url, "targetRevision": revision, "imageArchitecture": architecture,
                                            "imageMode": image_mode, "sourceFingerprint": source_fingerprint,
                                            "imagePullSecret": image_pull_secret,
                                            "ownerRunId": owner["runId"], "nodeId": owner["nodeId"], "activatedAt": now()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["install", "images", "activate"])
    parser.add_argument("--repo-url", default=GITHUB_REPO)
    parser.add_argument("--revision", default="main")
    parser.add_argument("--image-mode", choices=["local", "published"], default="local", help="Use prepared native images or committed architecture-specific published digests")
    parser.add_argument("--image-pull-secret", default="", help="Existing namespace Secret name for published private images; never a credential value")
    parser.add_argument("--output", type=Path, help="Fresh directory for safe bootstrap evidence; defaults to ignored state/runs")
    args = parser.parse_args()
    os.environ["PATH"] = str(ROOT / ".tools/platform/bin") + os.pathsep + os.environ.get("PATH", "")
    os.environ["KUBECONFIG"] = str(LOCAL.KUBECONFIG)
    STATE.mkdir(parents=True, exist_ok=True)
    logs = args.output.resolve() if args.output else STATE / "runs" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + args.command)
    if logs.exists():
        parser.error("Use a fresh bootstrap evidence directory")
    logs.mkdir(parents=True, exist_ok=False)
    with LOCAL.operation_lock():
        if args.command == "install":
            install(logs)
        elif args.command == "images":
            prepare_images(logs)
        else:
            if args.image_mode == "published":
                architecture = native_architecture()
            else:
                images = json.loads((STATE / "images.json").read_text())
                architecture = images["imageArchitecture"]
            activate(args.repo_url, args.revision, architecture, logs, image_mode=args.image_mode, image_pull_secret=args.image_pull_secret)
    print("PASS: ArgoCD " + args.command)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print("ArgoCD bootstrap failed: " + str(error), file=sys.stderr)
        sys.exit(1)
