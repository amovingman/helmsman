#!/usr/bin/env python3
"""Exercise automatic Git polling, self-healing and scoped pruning on owned kind.

Only the ignored, loopback HTTP Git fixture is pushed. No manual Argo sync or
refresh is performed. Durations describe local observations, not delivery SLOs.
https://argo-cd.readthedocs.io/en/stable/user-guide/auto_sync/
"""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent
SERVICES = ("auth", "users", "inventory", "notifications", "orders", "gateway")
APP_NAMES = ("helmsman-root",) + tuple("helmsman-" + name for name in SERVICES)
CLUSTER_REPO = "http://helmsman-git.helmsman-git.svc.cluster.local/helmsman.git"
VALUES = Path("deploy/argocd/apps/values.yaml")
PROBE = Path("charts/helmsman-service/templates/gitops-probe.yaml")
GUARD = "helmsman-untracked-guard"
PROBE_NAME = "helmsman-gitops-prune-probe"
SPEC = importlib.util.spec_from_file_location("helmsman_gitops_local", ROOT / "scripts/local-cluster.py")
LOCAL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LOCAL)


class GitOpsError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise GitOpsError(message)


def now():
    return datetime.now(timezone.utc).isoformat()


def safe_text(value):
    value = re.sub(r"(https?://)[^/\s@]+@", r"\1[REDACTED]@", str(value))
    return re.sub(r"v1\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}", "[REDACTED_TOKEN]", value)


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def validate_fixture_paths(repo, fixture, root=ROOT):
    require(repo.resolve().is_relative_to((root / ".cache").resolve()), "Fixture source must be inside project .cache")
    require(repo.resolve() == Path(fixture["sourcePath"]).resolve(), "Fixture source differs from ownership state")
    url = urlsplit(fixture["hostRepoURL"])
    require(url.scheme == "http" and url.hostname == "127.0.0.1" and url.port is not None
            and url.username is None and url.password is None and url.path == "/helmsman.git"
            and not url.query and not url.fragment, "Fixture origin must be the recorded loopback HTTP Git server")
    require(fixture.get("clusterRepoURL") == CLUSTER_REPO, "Unexpected in-cluster fixture URL")


def validate_git_directory(repo, git_directory):
    require((repo / ".git").is_dir() and (repo / ".git").resolve() == git_directory.resolve()
            and git_directory.resolve().is_relative_to(repo.resolve()), "Fixture Git metadata must be private to its clone, not a linked worktree")


def timeout_values(content, value):
    pattern = r"(?m)^gatewayReadHeaderTimeout: [^\n]+$"
    require(len(re.findall(pattern, content)) == 1, "Expected exactly one gatewayReadHeaderTimeout scalar")
    return re.sub(pattern, "gatewayReadHeaderTimeout: " + value, content)


def helm_parameter(app, name):
    values = [item.get("value") for item in app.get("spec", {}).get("source", {}).get("helm", {}).get("parameters", [])
              if item.get("name") == name]
    return values[0] if len(values) == 1 else None


def apps_ready(apps, revision, repo):
    if {app.get("metadata", {}).get("name") for app in apps} != set(APP_NAMES) or len(apps) != len(APP_NAMES):
        return False
    for app in apps:
        spec, status = app.get("spec", {}), app.get("status", {})
        source = spec.get("source", {})
        automatic = spec.get("syncPolicy", {}).get("automated", {})
        if (source.get("repoURL") != repo or source.get("targetRevision") != "main"
                or any(automatic.get(key) is not True for key in ("enabled", "prune", "selfHeal"))
                or status.get("sync", {}).get("status") != "Synced"
                or status.get("sync", {}).get("revision") != revision
                or status.get("health", {}).get("status") != "Healthy"
                or any(item.get("type", "").endswith("Error") for item in status.get("conditions", []))):
            return False
    return True


def deployment_ready(deployment):
    spec, status = deployment.get("spec", {}), deployment.get("status", {})
    desired = spec.get("replicas", 1)
    return (desired > 0 and status.get("observedGeneration", 0) >= deployment.get("metadata", {}).get("generation", 1)
            and all(status.get(field, 0) == desired for field in ("updatedReplicas", "availableReplicas", "readyReplicas")))


def metadata_snapshot(obj):
    meta = obj.get("metadata", {})
    return {key: meta.get(key) for key in ("name", "namespace", "uid", "generation", "resourceVersion", "deletionTimestamp")}


def application_snapshot(app):
    spec, status = app.get("spec", {}), app.get("status", {})
    source = spec.get("source", {})
    allowed = {"repoURL", "targetRevision", "imageArchitecture", "sourceFingerprint", "gatewayReadHeaderTimeout", "config.READ_HEADER_TIMEOUT", "image.tag"}
    return {"metadata": metadata_snapshot(app), "source": {key: safe_text(source.get(key)) if source.get(key) is not None else None for key in ("repoURL", "targetRevision", "path")},
            "parameters": [{"name": item["name"], "value": safe_text(item.get("value", ""))} for item in source.get("helm", {}).get("parameters", []) if item.get("name") in allowed],
            "project": spec.get("project"), "syncPolicy": spec.get("syncPolicy"),
            "sync": {key: status.get("sync", {}).get(key) for key in ("status", "revision", "revisions")},
            "health": {key: safe_text(status.get("health", {}).get(key, "")) for key in ("status", "message")},
            "reconciledAt": status.get("reconciledAt"),
            "conditions": [{"type": item.get("type"), "message": safe_text(item.get("message", ""))[:1600]} for item in status.get("conditions", [])],
            "operation": {key: status.get("operationState", {}).get(key) for key in ("phase", "startedAt", "finishedAt")},
            "resources": [{key: item.get(key) for key in ("group", "kind", "namespace", "name", "status", "health")} for item in status.get("resources", [])]}


def deployment_snapshot(obj):
    return {"metadata": metadata_snapshot(obj), "replicas": obj.get("spec", {}).get("replicas", 1),
            "checksum": obj.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {}).get("checksum/config"),
            "containers": [{key: container.get(key) for key in ("name", "image")} for container in obj.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])],
            "status": {key: obj.get("status", {}).get(key) for key in ("observedGeneration", "replicas", "updatedReplicas", "availableReplicas", "readyReplicas")}}


class Runner:
    def __init__(self, output, timeout=240):
        self.output, self.timeout = output, timeout
        self.stages = []
        self.latest = None
        self.fixture = None
        self.owner = None
        self.repo = None

    def command(self, command, timeout=60):
        try:
            result = subprocess.run(command, cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise GitOpsError(command[0] + " command timed out") from None
        with (self.output / "commands.jsonl").open("a") as log:
            log.write(json.dumps({"at": now(), "command": command, "exitCode": result.returncode}) + "\n")
        require(result.returncode == 0, command[0] + " failed: " + safe_text(result.stderr[-1600:]))
        return result.stdout

    def git(self, *args):
        return self.command(["git", "-C", str(self.repo), *args])

    def kube(self, *args):
        return self.command(["kubectl", "--kubeconfig", str(LOCAL.KUBECONFIG), "--context", "kind-helmsman", *args])

    def get(self, resource, name=None, namespace="helmsman"):
        args = ["get", resource]
        if name:
            args.append(name)
        args.extend(["--namespace", namespace, "--ignore-not-found", "-o", "json"])
        text = self.kube(*args)
        return json.loads(text) if text.strip() else None

    def ownership(self):
        owner = LOCAL.owned_cluster()
        for local_key, fixture_key in (("runId", "ownerRunId"), ("nodeId", "nodeId"), ("engineId", "engineId")):
            require(owner.get(local_key) and owner[local_key] == self.fixture.get(fixture_key), "Fixture cluster ownership mismatch: " + local_key)
        namespace = self.get("namespace", "helmsman")
        require(namespace and namespace.get("metadata", {}).get("labels", {}).get("helmsman.dev/local-owner") == owner["runId"], "Application namespace ownership mismatch")
        self.owner = owner

    def preflight(self, repo):
        state = ROOT / ".cache/helmsman-gitops/fixture.json"
        require(state.is_file(), "Create the owned GitOps fixture before running this test")
        self.fixture = json.loads(state.read_text())
        self.repo = repo.resolve()
        validate_fixture_paths(self.repo, self.fixture)
        require(LOCAL.KUBECONFIG.is_file() and not LOCAL.KUBECONFIG.stat().st_mode & 0o077, "Expected private project kubeconfig (mode 0600)")
        require(self.command(["kubectl", "--kubeconfig", str(LOCAL.KUBECONFIG), "config", "current-context"]).strip() == "kind-helmsman", "Unexpected project kubeconfig context")
        self.ownership()
        require(self.git("rev-parse", "--show-toplevel").strip() == str(self.repo), "Fixture must be its own working tree")
        validate_git_directory(self.repo, Path(self.git("rev-parse", "--absolute-git-dir").strip()))
        require(self.git("branch", "--show-current").strip() == "main", "Fixture must use branch main")
        require(not self.git("status", "--porcelain").strip(), "Fixture working tree must start clean")
        self.check_origin()
        require(not (self.repo / PROBE).exists(), "Prune probe already exists; preserve the old run and reset the fixture explicitly")
        require(re.search(r"(?m)^gatewayReadHeaderTimeout: 5s$", (self.repo / VALUES).read_text()), "Fixture timeout baseline must be 5s")
        require(self.get("configmap", GUARD), "Bootstrap the untracked guard ConfigMap first")
        return self.git("rev-parse", "HEAD").strip()

    def check_origin(self):
        validate_fixture_paths(self.repo, self.fixture)
        require(self.git("remote", "get-url", "origin").strip() == self.fixture["hostRepoURL"], "Origin differs from fixture URL")
        require(self.git("remote", "get-url", "--push", "origin").strip() == self.fixture["hostRepoURL"], "Push origin differs from fixture URL")

    def snapshot(self):
        apps = [item for item in self.get("applications.argoproj.io", namespace="argocd").get("items", []) if item["metadata"]["name"] in APP_NAMES]
        deployments = [item for item in self.get("deployments").get("items", []) if item["metadata"]["name"] in SERVICES]
        maps = {name: self.get("configmap", name) for name in ("gateway", GUARD, PROBE_NAME)}
        self.latest = {"at": now(), "applications": [application_snapshot(item) for item in apps],
                       "deployments": [deployment_snapshot(item) for item in deployments],
                       "configmaps": {name: {"metadata": metadata_snapshot(item),
                                              "trackingId": item.get("metadata", {}).get("annotations", {}).get("argocd.argoproj.io/tracking-id"),
                                              "readHeaderTimeout": item.get("data", {}).get("READ_HEADER_TIMEOUT") if name == "gateway" else None} if item else None
                                      for name, item in maps.items()}}
        return {"apps": apps, "deployments": deployments, "maps": maps}

    def ready(self, state, revision):
        return (apps_ready(state["apps"], revision, self.fixture["clusterRepoURL"])
                and {item["metadata"]["name"] for item in state["deployments"]} == set(SERVICES)
                and all(deployment_ready(item) for item in state["deployments"]))

    def wait(self, name, predicate, started=None):
        start = time.monotonic() if started is None else started
        record = {"name": name, "startedAt": now(), "status": "running"}
        self.stages.append(record)
        try:
            while True:
                state = self.snapshot()
                write_json(self.output / (name + ".json"), self.latest if self.latest is not None else state)
                if predicate(state):
                    record.update(status="passed", finishedAt=now(), observedSeconds=round(time.monotonic() - start, 3))
                    print(name + ": passed", flush=True)
                    return state
                require(time.monotonic() - start < self.timeout, name + " timed out after " + str(self.timeout) + "s")
                time.sleep(2)
        except BaseException as error:
            record.update(status="failed", finishedAt=now(), observedSeconds=round(time.monotonic() - start, 3), error=safe_text(error))
            raise
        finally:
            write_json(self.output / "stages.json", self.stages)

    def commit_push(self, message, paths):
        self.ownership()
        self.check_origin()
        self.git("add", "--", *[str(path) for path in paths])
        staged = set(self.git("diff", "--cached", "--name-only").splitlines())
        require(staged == {str(path) for path in paths}, "Unexpected staged fixture changes")
        self.git("-c", "user.name=Helmsman GitOps Test", "-c", "user.email=gitops-test@example.invalid", "commit", "-m", message)
        revision = self.git("rev-parse", "HEAD").strip()
        started = time.monotonic()
        self.git("push", "origin", "HEAD:refs/heads/main")
        require(not self.git("status", "--porcelain").strip(), "Fixture must be clean after push")
        with (self.output / "fixture-commits.jsonl").open("a") as log:
            log.write(json.dumps({"at": now(), "revision": revision, "message": message, "paths": sorted(staged)}) + "\n")
        return revision, started

    def mutate(self, resource, name, operation, patch=None):
        require((resource, name) in {("deployment", "gateway"), ("deployment", "users"), ("application", "helmsman-gateway")}, "Mutation is outside the fixture allowlist")
        self.ownership()
        namespace = "argocd" if resource == "application" else "helmsman"
        obj = self.get(resource, name, namespace)
        require(obj is not None, "Expected tracked resource before mutation")
        tracking = obj.get("metadata", {}).get("annotations", {}).get("argocd.argoproj.io/tracking-id", "")
        expected = "helmsman-root:" if resource == "application" else "helmsman-" + name + ":"
        require(tracking.startswith(expected), "Resource is not tracked by the expected Application")
        if operation == "patch":
            output = self.kube("patch", resource, name, "--namespace", namespace, "--type=json", "--patch", json.dumps(patch), "-o", "json")
            changed = json.loads(output)
            safe = application_snapshot(changed) if resource == "application" else deployment_snapshot(changed)
        else:
            require(operation == "delete" and resource == "deployment" and name == "users", "Only the tracked users Deployment may be deleted")
            self.kube("delete", resource, name, "--namespace", namespace, "--wait=false")
            safe = {"deleted": metadata_snapshot(obj)}
        write_json(self.output / ("mutation-" + resource + "-" + name + ".json"), {"at": now(), "operation": operation, "patch": patch, "observed": safe})
        return obj

    def execute(self, repo):
        revision = self.preflight(repo)
        before = self.wait("01-baseline", lambda state: self.ready(state, revision))
        guard_uid = before["maps"][GUARD]["metadata"]["uid"]
        gateway = next(item for item in before["deployments"] if item["metadata"]["name"] == "gateway")
        require(gateway["spec"].get("replicas") == 2, "Expected gateway baseline of two replicas")
        old_checksum = deployment_snapshot(gateway)["checksum"]
        old_generation = gateway["metadata"]["generation"]
        values = self.repo / VALUES
        original_values = values.read_text()
        values.write_text(timeout_values(original_values, "6s"))
        (self.repo / PROBE).write_text('{{- if eq .Values.serviceName "gateway" }}\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: ' + PROBE_NAME + '\n  labels:\n    helmsman.dev/gitops-probe: "true"\ndata:\n  purpose: "scoped-prune-test"\n{{- end }}\n')
        revision, started = self.commit_push("test: change gateway timeout and add scoped prune probe", [VALUES, PROBE])

        def git_changed(state):
            deploy = next((item for item in state["deployments"] if item["metadata"]["name"] == "gateway"), {})
            probe = state["maps"][PROBE_NAME]
            config = state["maps"]["gateway"] or {}
            return (self.ready(state, revision) and config.get("data", {}).get("READ_HEADER_TIMEOUT") == "6s"
                    and deployment_snapshot(deploy)["checksum"] != old_checksum
                    and deploy.get("metadata", {}).get("generation", 0) > old_generation
                    and probe is not None and probe.get("metadata", {}).get("annotations", {}).get("argocd.argoproj.io/tracking-id", "").startswith("helmsman-gateway:"))

        changed = self.wait("02-git-polling-sync", git_changed, started)
        changed_checksum = deployment_snapshot(next(item for item in changed["deployments"] if item["metadata"]["name"] == "gateway"))["checksum"]
        started = time.monotonic()
        self.mutate("deployment", "gateway", "patch", [{"op": "test", "path": "/spec/replicas", "value": 2}, {"op": "replace", "path": "/spec/replicas", "value": 1}])
        self.wait("03-deployment-drift", lambda state: self.ready(state, revision) and next(item for item in state["deployments"] if item["metadata"]["name"] == "gateway")["spec"].get("replicas") == 2, started)
        child = next(item for item in changed["apps"] if item["metadata"]["name"] == "helmsman-gateway")
        parameters = child["spec"]["source"]["helm"]["parameters"]
        indexes = [index for index, item in enumerate(parameters) if item.get("name") == "config.READ_HEADER_TIMEOUT"]
        require(len(indexes) == 1 and parameters[indexes[0]]["value"] == "6s", "Expected gateway timeout Helm parameter")
        path = "/spec/source/helm/parameters/" + str(indexes[0]) + "/value"
        started = time.monotonic()
        self.mutate("application", "helmsman-gateway", "patch", [{"op": "test", "path": path, "value": "6s"}, {"op": "replace", "path": path, "value": "7s"}])
        self.wait("04-child-application-drift", lambda state: self.ready(state, revision)
                  and helm_parameter(next(item for item in state["apps"] if item["metadata"]["name"] == "helmsman-gateway"), "config.READ_HEADER_TIMEOUT") == "6s"
                  and (state["maps"]["gateway"] or {}).get("data", {}).get("READ_HEADER_TIMEOUT") == "6s"
                  and deployment_snapshot(next(item for item in state["deployments"] if item["metadata"]["name"] == "gateway"))["checksum"] == changed_checksum, started)
        started = time.monotonic()
        removed = self.mutate("deployment", "users", "delete")
        old_uid = removed["metadata"]["uid"]
        self.wait("05-deployment-deletion", lambda state: self.ready(state, revision)
                  and next(item for item in state["deployments"] if item["metadata"]["name"] == "users")["metadata"]["uid"] != old_uid, started)
        (self.repo / PROBE).unlink()
        revision, started = self.commit_push("test: remove tracked scoped prune probe", [PROBE])
        self.wait("06-git-prune", lambda state: self.ready(state, revision) and state["maps"][PROBE_NAME] is None
                  and state["maps"][GUARD] is not None and state["maps"][GUARD]["metadata"]["uid"] == guard_uid, started)
        values.write_text(original_values)
        revision, started = self.commit_push("test: restore gateway timeout baseline", [VALUES])
        final = self.wait("07-restored-baseline", lambda state: self.ready(state, revision)
                          and (state["maps"]["gateway"] or {}).get("data", {}).get("READ_HEADER_TIMEOUT") == "5s"
                          and deployment_snapshot(next(item for item in state["deployments"] if item["metadata"]["name"] == "gateway"))["checksum"] == old_checksum
                          and state["maps"][PROBE_NAME] is None and state["maps"][GUARD] is not None
                          and state["maps"][GUARD]["metadata"]["uid"] == guard_uid, started)
        return {"status": "passed", "finishedAt": now(), "fixtureRevision": revision, "applicationDeployments": len(final["deployments"]),
                "stages": self.stages, "limitations": ["Local disposable HTTP Git fixture, not GitHub delivery latency", "No capacity or zero-downtime claim from deliberate drift/deletion tests", "Existing in-memory fixtures remain ephemeral"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True, help="Owned ignored fixture clone; never the real project repository")
    parser.add_argument("--output", type=Path, required=True, help="Fresh evidence directory")
    args = parser.parse_args()
    require(not args.output.exists(), "Evidence output must be a fresh directory")
    args.output.mkdir(parents=True)
    runner = Runner(args.output)
    write_json(args.output / "run.json", {"startedAt": now(), "context": "kind-helmsman", "namespace": "helmsman", "repo": str(args.repo.resolve()), "timeoutPerStageSeconds": runner.timeout})
    try:
        with LOCAL.operation_lock():
            result = runner.execute(args.repo)
        write_json(args.output / "result.json", result)
    except BaseException as error:
        write_json(args.output / "result.json", {"status": "failed", "finishedAt": now(), "error": safe_text(error), "stages": runner.stages,
                                                "note": "Failed attempts and desired Git changes are preserved; no hidden rollback or manual Argo refresh was performed"})
        print(safe_text(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
