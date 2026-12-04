#!/usr/bin/env python3
"""Validate pinned ArgoCD Core, restricted projects and six app-of-apps renders."""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("gitops_static_bootstrap", ROOT / "scripts/bootstrap-argocd.py")
BOOT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BOOT)
HELM = str(ROOT / ".tools/platform/bin/helm")
KUBECTL = str(ROOT / ".tools/platform/bin/kubectl")
CHART = "deploy/argocd/apps"


def run(command):
    result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr + result.stdout
    return result.stdout


def parse(raw):
    return [doc for doc in json.loads(subprocess.check_output(["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load_stream(STDIN.read))"], input=raw, text=True)) if doc]


source = json.loads((ROOT / "deploy/argocd/core/upstream/source.json").read_text())
assert hashlib.sha256((ROOT / "deploy/argocd/core/upstream/core-install.yaml").read_bytes()).hexdigest() == source["sha256"]
core = parse(run([KUBECTL, "kustomize", "deploy/argocd/core"]))
lock = json.loads((ROOT / "deploy/argocd/core/image-lock.json").read_text())
allowed_images = {entry["image"] for entry in lock.values()}
workloads = [doc for doc in core if doc["kind"] in ("Deployment", "StatefulSet")]
for workload in workloads:
    if workload["spec"].get("replicas", 1) == 0:
        continue
    pod = workload["spec"]["template"]["spec"]
    for container in pod["containers"] + pod.get("initContainers", []):
        assert container["image"] in allowed_images
        for dimension in ("requests", "limits"):
            assert {"cpu", "memory"}.issubset(container["resources"][dimension])
assert next(doc for doc in workloads if doc["metadata"]["name"] == "argocd-applicationset-controller")["spec"]["replicas"] == 0
config = next(doc for doc in core if doc["kind"] == "ConfigMap" and doc["metadata"]["name"] == "argocd-cm")
assert config["data"]["application.resourceTrackingMethod"] == "annotation"
projects = BOOT.yaml_documents(ROOT / "deploy/argocd/projects.yaml")
assert {p["metadata"]["name"] for p in projects} == {"helmsman-root", "helmsman-services"}
for project in projects:
    assert project["spec"]["sourceRepos"] == [BOOT.GITHUB_REPO]
    assert project["spec"]["clusterResourceWhitelist"] == []
    permitted = {(entry["group"], entry["kind"]) for entry in project["spec"]["namespaceResourceWhitelist"]}
    assert permitted == ({("argoproj.io", "Application")} if project["metadata"]["name"] == "helmsman-root" else {("apps", "Deployment"), ("", "Service"), ("", "ConfigMap"), ("networking.k8s.io", "Ingress"), ("autoscaling", "HorizontalPodAutoscaler")})
run([HELM, "lint", CHART, "--strict"])
values = BOOT.yaml_documents(ROOT / CHART / "values.yaml")[0]
assert re.fullmatch(r"[a-f0-9]{64}", values["sourceFingerprint"])
current_fingerprint = BOOT.LOCAL.build_inputs()["fingerprint"]
for arch, repo in (("arm64", BOOT.GITHUB_REPO), ("amd64", "http://helmsman-git.helmsman-git.svc.cluster.local/helmsman.git")):
    for mode in ("local", "published"):
        apps = parse(run([HELM, "template", "helmsman-root", CHART, "--set-string", "imageArchitecture=" + arch, "--set-string", "repoURL=" + repo,
                          "--set-string", "imageMode=" + mode, "--set-string", "sourceFingerprint=" + current_fingerprint]))
        assert {app["metadata"]["name"] for app in apps} == {"helmsman-" + name for name in BOOT.LOCAL.SERVICES} and len(apps) == 6
        for app in apps:
            spec = app["spec"]
            service = app["metadata"]["name"].removeprefix("helmsman-")
            assert spec["source"]["repoURL"] == repo and spec["source"]["path"] == "charts/helmsman-service"
            assert spec["destination"] == {"server": "https://kubernetes.default.svc", "namespace": "helmsman"}
            helm = spec["source"]["helm"]
            assert helm["releaseName"] == service
            expected_files = ["../../deploy/" + service + "/values.yaml"]
            if mode == "published":
                expected_files.append("../../deploy/" + service + "/image-" + arch + ".json")
            assert helm["valueFiles"] == expected_files
            assert not helm.get("ignoreMissingValueFiles", False)
            assert spec["syncPolicy"]["automated"] == {"enabled": True, "prune": True, "selfHeal": True, "allowEmpty": False}
            expected_parameters = []
            if mode == "local":
                expected_parameters.append({"name": "image.tag", "value": "gitops-" + arch + "-" + current_fingerprint[:12], "forceString": True})
            if service == "gateway":
                expected_parameters.append({"name": "config.READ_HEADER_TIMEOUT", "value": values["gatewayReadHeaderTimeout"], "forceString": True})
            assert helm.get("parameters", []) == expected_parameters
root = BOOT.yaml_documents(ROOT / "deploy/argocd/root.yaml")[0]
assert not root["metadata"].get("finalizers") and root["spec"]["source"]["path"] == CHART
for value in ("imageMode=other", "imagePullSecret=Bad_Name", "imageArchitecture=386", "sourceFingerprint=bad", "repoURL=https://example.com/x.git", "gatewayReadHeaderTimeout=0s", "targetRevision=", "unexpected=true"):
    rejected = subprocess.run([HELM, "template", "test", CHART, "--set-string", value], capture_output=True, text=True)
    assert rejected.returncode != 0, value
print("PASS: pinned Core checksum/images/resources, scoped projects, six local/published apps on ARM64/AMD64, current local source override and invalid configuration guards")
