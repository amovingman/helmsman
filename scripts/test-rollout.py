#!/usr/bin/env python3
"""Record one bounded local Helm image rollout under authenticated k6 traffic.

This is a single local Kubernetes trial, not GitOps delivery timing or a capacity
benchmark. It never reads Kubernetes Secrets or rolls back a failed deployment.
"""
import argparse
import importlib.util
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
SERVICES = {"gateway", "auth", "users", "orders", "inventory", "notifications"}
TOKEN = re.compile(r"v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
SPEC = importlib.util.spec_from_file_location("helmsman_rollout_cluster", ROOT / "scripts/local-cluster.py")
LOCAL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LOCAL)


class RolloutError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise RolloutError(message)


def now():
    return datetime.now(timezone.utc).isoformat()


def sanitize(value, secrets):
    for secret in secrets:
        if secret:
            value = value.replace(secret, "[REDACTED]")
    return TOKEN.sub("[REDACTED_TOKEN]", value)


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def validate_summary(data, expected, allow_boundary=False):
    metrics = data.get("metrics", {})

    def metric(name, field):
        value = metrics.get(name, {}).get("values", {}).get(field)
        require(type(value) in {int, float} and math.isfinite(value), "Missing or invalid k6 metric: " + name)
        return value

    requests = metric("business_requests", "count")
    completed = metric("iterations", "count")
    successes = metric("business_successes", "count")
    failures = metric("business_failures", "count")
    timeouts = metric("request_timeouts", "count")
    http_failures = metric("http_req_failed", "rate")
    check_failures = metric("checks", "fails")
    require(metric("checks", "passes") == requests and metric("checks", "rate") == 1, "Business check count is incomplete")
    drops = metric("dropped_iterations", "count") if "dropped_iterations" in metrics else 0
    # k6 v2.4 schedules at t=0 and selects between its endpoint timer and
    # duration cancellation; one endpoint iteration can win that race.
    # https://github.com/grafana/k6/blob/v2.4.0/lib/executor/constant_arrival_rate.go#L301-L336
    accepted = {expected, expected + 1} if allow_boundary else {expected}
    require(requests in accepted and successes == completed == requests, "k6 did not complete the bounded scheduled business workload successfully")
    require(failures == timeouts == http_failures == check_failures == drops == 0, "Traffic had HTTP/business/check/timeout/drop failures")
    return {"businessRequests": requests, "successfulRequests": successes, "completedIterations": completed,
            "nominalBusinessRequests": expected, "boundaryExtraIteration": requests - expected, "businessFailures": failures,
            "httpFailureRate": http_failures, "failedChecks": check_failures, "requestTimeouts": timeouts,
            "droppedIterations": drops, "p99Milliseconds": metric("http_req_duration{workload:order-read}", "p(99)")}


def canonical_image(image):
    # Docker Hub familiar names: https://github.com/distribution/reference/blob/main/normalize.go
    first, separator, remainder = image.partition("/")
    if separator and first in {"docker.io", "index.docker.io"}:
        path = remainder
    elif separator and ("." in first or ":" in first or first == "localhost"):
        return image
    else:
        path = image
    return "docker.io/" + ("library/" if "/" not in path else "") + path


def runtime_digest(identity):
    match = re.search(r"(?:^|@|://)(sha256:[a-f0-9]{64})$", identity)
    return match.group(1) if match else None


def candidate_identity(inspection, target):
    status = inspection.get("status", {})
    tags, repo_digests = status.get("repoTags", []), status.get("repoDigests", [])
    require(any(canonical_image(tag) == canonical_image(target) for tag in tags), "Loaded candidate image does not own the requested tag")
    identities = {runtime_digest(value) for value in [status.get("id", ""), *repo_digests]}
    require(None not in identities and bool(identities), "Loaded candidate has incomplete digest identity evidence")
    return {"id": status["id"], "repoTags": tags, "repoDigests": repo_digests, "acceptedRuntimeDigests": sorted(identities)}


def validate_image_change(before, after, target, expected):
    deployment = next(item for item in after["deployments"] if item["name"] == "gateway")
    replicas = deployment["replicas"]
    require(deployment["observedGeneration"] >= deployment["generation"] and replicas >= 2 and all(deployment[field] == replicas for field in ["updatedReplicas", "availableReplicas", "readyReplicas"]), "Target Deployment is not fully available at its observed revision")
    require(next(item["image"] for item in deployment["containers"] if item["name"] == "gateway") == target, "Deployment does not select the target image")
    old_ids = {runtime_digest(container["imageID"]) for pod in before["pods"] if pod["service"] == "gateway" and not pod["deleting"] for container in pod["containers"] if container["name"] == "gateway"}
    active = [pod for pod in after["pods"] if pod["service"] == "gateway" and not pod["deleting"]]
    require(len(active) == replicas and bool(old_ids) and None not in old_ids, "Runtime image identity evidence is incomplete")
    require(not old_ids.intersection(expected["acceptedRuntimeDigests"]), "Loaded candidate still identifies a previous runtime image")
    new_ids = set()
    for pod in active:
        containers = [item for item in pod["containers"] if item["name"] == "gateway"]
        require(len(containers) == 1 and containers[0]["ready"] and canonical_image(containers[0]["image"]) == canonical_image(target), "Target pod does not select the expected ready image")
        identity = runtime_digest(containers[0]["imageID"])
        require(identity is not None and identity in expected["acceptedRuntimeDigests"] and identity not in old_ids, "Target pod does not match the verified loaded candidate digest")
        new_ids.add(identity)
    require(len(new_ids) == 1, "Target pods do not agree on one verified runtime image digest")


def kubectl_command(*arguments):
    return ["kubectl", "--kubeconfig", str(LOCAL.KUBECONFIG), "--context", "kind-helmsman", *arguments]


def verify_owner(recorder, expected_run=None):
    owner = LOCAL.owned_cluster()
    namespace = json.loads(recorder.kubectl("get", "namespace", "helmsman", "--output", "json"))
    require(namespace.get("metadata", {}).get("labels", {}).get("helmsman.dev/local-owner") == owner["runId"], "Application namespace ownership mismatch")
    require(expected_run is None or expected_run == owner["runId"], "Cluster ownership changed during the trial")
    return owner["runId"]


class Recorder:
    def __init__(self, output, secrets):
        self.output, self.secrets = output, secrets
        self.commands, self.snapshots = [], []

    def run(self, command, timeout=30):
        entry = {"command": command, "startedAt": now()}
        self.commands.append(entry)
        try:
            completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            entry.update(completedAt=now(), error=type(error).__name__)
            raise RolloutError(command[0] + " did not complete") from None
        entry.update(completedAt=now(), exitCode=completed.returncode)
        output = sanitize(completed.stdout + completed.stderr, self.secrets)
        if completed.returncode:
            error_file = "command-error-" + str(len(self.commands)) + ".txt"
            (self.output / error_file).write_text(output)
            entry["errorOutput"] = error_file
            raise RolloutError(command[0] + " failed; see " + error_file)
        return completed.stdout

    def kubectl(self, *arguments):
        return self.run(kubectl_command("--namespace", "helmsman", *arguments))

    def snapshot(self):
        deployments = json.loads(self.kubectl("get", "deployments", "--selector", "app.kubernetes.io/part-of=helmsman", "--output", "json"))["items"]
        pods = json.loads(self.kubectl("get", "pods", "--selector", "app.kubernetes.io/part-of=helmsman", "--output", "json"))["items"]
        require({item["metadata"]["name"] for item in deployments} == SERVICES, "Expected exactly six application Deployments")
        state = {"recordedAt": now(), "epochSeconds": time.time(), "deployments": [], "pods": []}
        for item in deployments:
            metadata, spec, status = item["metadata"], item["spec"], item.get("status", {})
            state["deployments"].append({"name": metadata["name"], "uid": metadata["uid"], "generation": metadata["generation"],
                "revision": metadata.get("annotations", {}).get("deployment.kubernetes.io/revision"), "replicas": spec.get("replicas", 1),
                "observedGeneration": status.get("observedGeneration", 0), "updatedReplicas": status.get("updatedReplicas", 0),
                "availableReplicas": status.get("availableReplicas", 0), "readyReplicas": status.get("readyReplicas", 0),
                "containers": [{"name": value["name"], "image": value["image"]} for value in spec["template"]["spec"]["containers"]]})
        for item in pods:
            state["pods"].append({"name": item["metadata"]["name"], "service": item["metadata"]["labels"].get("app.kubernetes.io/name"),
                "deleting": bool(item["metadata"].get("deletionTimestamp")), "phase": item.get("status", {}).get("phase"),
                "containers": [{"name": value["name"], "image": value.get("image", ""), "imageID": value.get("imageID", ""),
                                "ready": value.get("ready", False), "restartCount": value.get("restartCount", 0)} for value in item.get("status", {}).get("containerStatuses", [])]})
        self.snapshots.append(state)
        write_json(self.output / "timeline.json", self.snapshots)
        return state

    def events(self):
        events = json.loads(self.kubectl("get", "events", "--output", "json"))["items"]
        return [{"reason": item.get("reason"), "message": sanitize(item.get("message", ""), self.secrets),
                 "objectKind": item.get("involvedObject", {}).get("kind"), "objectName": item.get("involvedObject", {}).get("name"),
                 "count": item.get("count"), "firstTimestamp": item.get("firstTimestamp"), "lastTimestamp": item.get("lastTimestamp")} for item in events]

    def k6(self, script, label, rate, duration):
        # Do not inherit k6 debug/cloud/config settings or unrelated credentials.
        environment = {name: value for name, value in os.environ.items() if name in {"PATH", "HOME", "TMPDIR", "SystemRoot", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "SSL_CERT_FILE", "SSL_CERT_DIR"}}
        environment.update(DEMO_PASSWORD=os.environ["DEMO_PASSWORD"], BASE_URL=self.base_url, INGRESS_HOST=self.host,
                           SUMMARY_PATH=str(self.output / (label + "-summary.json")), REQUEST_RATE=str(rate), DURATION_SECONDS=str(duration),
                           K6_NO_USAGE_REPORT="true", K6_NO_COLOR="true", K6_QUIET="true", K6_LOG_FORMAT="raw", K6_ADDRESS="127.0.0.1:0")
        configuration = self.output / "k6-config.json"
        configuration.write_text("{}\n")
        environment["K6_CONFIG"] = str(configuration)
        command = ["k6", "run", str(ROOT / "tests/k6" / script)]
        self.commands.append({"command": command, "startedAt": now(), "label": label})
        with (self.output / (label + ".log")).open("w") as log:
            return subprocess.Popen(command, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT, text=True)


def execute():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Distinct, already-loaded helmsman/gateway:<tag>")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8088")
    parser.add_argument("--host", default="helmsman.local")
    parser.add_argument("--rate", type=int, default=25)
    parser.add_argument("--duration", type=int, default=90, help="Steady traffic seconds; not a capacity benchmark")
    parser.add_argument("--pre-seconds", type=int, default=10)
    parser.add_argument("--post-seconds", type=int, default=10)
    args = parser.parse_args()
    require(bool(re.fullmatch(r"helmsman/gateway:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", args.image)) and args.image.rsplit(":", 1)[1] not in {"latest", "local-placeholder"}, "Use a concrete helmsman/gateway image tag")
    require(1 <= args.rate <= 100 and 45 <= args.duration <= 600 and 10 <= args.pre_seconds <= 60 and 10 <= args.post_seconds <= 60 and args.duration >= args.pre_seconds + args.post_seconds + 20, "Choose bounded traffic with at least ten seconds before and after rollout")
    url = urlparse(args.base_url)
    require(url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"} and not url.username and not url.password and url.path in {"", "/"} and not url.query and not url.fragment, "Base URL must be a local HTTP ingress")
    require(bool(re.fullmatch(r"[A-Za-z0-9.-]+", args.host)), "Invalid ingress hostname")
    require(bool(os.environ.get("DEMO_PASSWORD")), "DEMO_PASSWORD must be supplied through the environment")
    require(bool(os.environ.get("KUBECONFIG")) and Path(os.environ["KUBECONFIG"]).resolve() == LOCAL.KUBECONFIG.resolve() and LOCAL.KUBECONFIG.is_file(), "KUBECONFIG must be the owned project .cache/helmsman-kubeconfig file")
    output = args.output.resolve()
    require(not output.exists() or not any(output.iterdir()), "Refusing to overwrite prior rollout evidence")
    output.mkdir(parents=True, exist_ok=True)
    recorder = Recorder(output, [os.environ["DEMO_PASSWORD"], os.environ.get("AUTH_SIGNING_KEY", "")])
    recorder.base_url, recorder.host = args.base_url.rstrip("/"), args.host
    result = {"status": "failed", "startedAt": now(), "workload": "authenticated seeded order read", "targetImage": args.image,
              "ratePerSecond": args.rate, "durationSeconds": args.duration, "preSeconds": args.pre_seconds, "postSeconds": args.post_seconds,
              "namespace": "helmsman", "baseURL": recorder.base_url, "ingressHost": args.host,
              "timingScope": "one local Helm/Kubernetes image rollout; not Git commit to GitOps health"}
    smoke, load, upgrade = None, None, None
    context_verified = False
    try:
        context = recorder.run(kubectl_command("config", "current-context")).strip()
        require(context == "kind-helmsman", "Rollout is restricted to context kind-helmsman")
        result["ownerRunId"] = verify_owner(recorder)
        context_verified = True
        result["context"] = context
        expected = candidate_identity(json.loads(recorder.run(["docker", "exec", "helmsman-control-plane", "crictl", "inspecti", args.image])), args.image)
        write_json(output / "candidate-image.json", expected)
        result["sourceSha"] = recorder.run(["git", "rev-parse", "HEAD"]).strip()
        result["sourceDirty"] = bool(recorder.run(["git", "status", "--porcelain"]).strip())
        result["toolVersions"] = {name: recorder.run(command).strip() for name, command in {
            "k6": ["k6", "version"], "helm": ["helm", "version", "--short"], "kubectl": kubectl_command("version", "--client", "--output", "json")}.items()}
        before = recorder.snapshot()
        write_json(output / "before.json", before)
        current = next(value for value in before["deployments"] if value["name"] == "gateway")
        require(current["replicas"] >= 2 and current["availableReplicas"] == current["replicas"] and current["readyReplicas"] == current["replicas"], "Gateway needs at least two available replicas before traffic")
        require(next(value["image"] for value in current["containers"] if value["name"] == "gateway") != args.image, "The target image must change")
        smoke = recorder.k6("smoke.js", "smoke", args.rate, args.duration)
        require(smoke.wait(timeout=90) == 0, "k6 smoke failed")
        result["smoke"] = validate_summary(json.loads((output / "smoke-summary.json").read_text()), expected=10)
        load = recorder.k6("rollout.js", "rollout", args.rate, args.duration)
        deadline = time.monotonic() + 30
        marker = None
        while time.monotonic() < deadline:
            require(load.poll() is None, "k6 ended before verified traffic started")
            marker = re.search(r"HELMSMAN_TRAFFIC_STARTED ([0-9]{13})", (output / "rollout.log").read_text())
            if marker:
                break
            time.sleep(.1)
        require(marker is not None, "No validated business-traffic startup marker")
        traffic_start = int(marker.group(1)) / 1000
        require(-1 <= time.time() - traffic_start <= 30, "Traffic startup timestamp is invalid")
        result["firstBusinessIterationEpochSeconds"] = traffic_start
        while time.time() < traffic_start + args.pre_seconds:
            require(load.poll() is None, "Traffic ended during the pre-rollout window")
            time.sleep(.1)
        require(time.time() < traffic_start + args.duration - args.post_seconds - 1, "Insufficient remaining traffic window")
        verify_owner(recorder, result["ownerRunId"])
        repository, tag = args.image.rsplit(":", 1)
        command = ["helm", "upgrade", "gateway", str(ROOT / "charts/helmsman-service"), "--namespace", "helmsman", "--kubeconfig", str(LOCAL.KUBECONFIG), "--kube-context", "kind-helmsman", "--reuse-values",
                   "--set-string", "image.repository=" + repository, "--set-string", "image.tag=" + tag, "--set-string", "image.digest=", "--wait", "--timeout", "180s"]
        result["imageChangeStartedAt"] = now()
        result["preRolloutTrafficSeconds"] = round(time.time() - traffic_start, 3)
        started = time.monotonic()
        recorder.commands.append({"command": command, "startedAt": now(), "label": "upgrade"})
        with (output / "helm-upgrade.log").open("w") as log:
            upgrade = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, text=True)
        while upgrade.poll() is None:
            require(load.poll() is None, "Traffic ended before the image rollout completed")
            require(time.monotonic() - started < 185, "Helm image rollout exceeded its bound")
            recorder.snapshot()
            time.sleep(1)
        require(upgrade.returncode == 0, "Helm upgrade failed; see helm-upgrade.log")
        rollout_status = recorder.kubectl("rollout", "status", "deployment/gateway", "--timeout=20s")
        (output / "kubectl-rollout-status.txt").write_text(rollout_status)
        after = recorder.snapshot()
        write_json(output / "after.json", after)
        validate_image_change(before, after, args.image, expected)
        ready = time.time()
        result.update(imageReadyAt=now(), rolloutSeconds=round(time.monotonic() - started, 3),
                      postRolloutTrafficSeconds=round(traffic_start + args.duration - ready - 1, 3))
        require(result["postRolloutTrafficSeconds"] >= args.post_seconds and load.poll() is None, "Target image did not become ready early enough for the post-rollout traffic window")
        while load.poll() is None:
            require(time.time() < traffic_start + args.duration + 30, "k6 exceeded the bounded traffic run")
            recorder.snapshot()
            time.sleep(1)
        result["k6ExitCode"] = load.returncode
        require(load.returncode == 0, "k6 rollout thresholds failed")
        result["traffic"] = validate_summary(json.loads((output / "rollout-summary.json").read_text()), expected=args.rate * args.duration, allow_boundary=True)
        result["status"] = "passed"
    except Exception as error:
        result["error"] = sanitize(type(error).__name__ + ": " + str(error), recorder.secrets)
    finally:
        for label, process in [("upgrade", upgrade), ("smoke", smoke), ("rollout", load)]:
            if process is not None and process.poll() is None:
                process.send_signal(signal.SIGTERM if label == "upgrade" else signal.SIGINT)
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    process.kill(); process.wait(timeout=5)
            if process is not None:
                entry = next(item for item in recorder.commands if item.get("label") == label)
                entry.update(completedAt=now(), exitCode=process.returncode)
        if context_verified:
            try:
                write_json(output / "events.json", recorder.events())
            except Exception as error:
                result["eventCaptureError"] = type(error).__name__
                result["status"] = "failed"
        redacted = []
        for path in output.iterdir():
            if path.is_file():
                text = path.read_text(); safe = sanitize(text, recorder.secrets)
                if safe != text:
                    path.write_text(safe); redacted.append(path.name)
        if redacted:
            result.update(status="failed", redactedOutputs=redacted)
        result["completedAt"] = now()
        write_json(output / "commands.json", recorder.commands)
        write_json(output / "result.json", result)
    require(result["status"] == "passed", result.get("error", "Rollout evidence checks failed"))
    print("PASS: one local image rollout under complete authenticated business traffic; see " + str(output / "result.json"))


def main():
    with LOCAL.operation_lock():
        execute()


if __name__ == "__main__":
    try:
        main()
    except (RolloutError, OSError, ValueError) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        sys.exit(1)
