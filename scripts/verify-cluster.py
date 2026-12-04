#!/usr/bin/env python3
"""Verify Helmsman's local cluster through ingress and private port-forwards.

Requires an explicit KUBECONFIG selecting kind-helmsman and DEMO_PASSWORD.
Does not mutate Kubernetes resources or read Secrets. Temporary port-forwards
are owned by this process and always stopped; output directories are immutable.
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
import uuid


SERVICES = ("gateway", "auth", "users", "orders", "inventory", "notifications")
CONTEXT = "kind-helmsman"
NAMESPACE = "helmsman"
TOKEN = re.compile(r"v1\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}")
QUANTITY = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))(Ki|Mi|Gi|Ti|Pi|Ei|[numkKMGTPE])?")
MULTIPLIERS = {"": Decimal(1), "n": Decimal("1e-9"), "u": Decimal("1e-6"), "m": Decimal("1e-3"),
               "k": Decimal("1e3"), "K": Decimal("1e3"), "M": Decimal("1e6"), "G": Decimal("1e9"),
               "T": Decimal("1e12"), "P": Decimal("1e15"), "E": Decimal("1e18")}
MULTIPLIERS.update({unit + "i": Decimal(1024) ** (index + 1) for index, unit in enumerate("KMGTPE")})


class CheckError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise CheckError(message)


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def quantity(value):
    match = QUANTITY.fullmatch(value) if isinstance(value, str) else None
    require(match is not None, "Invalid Kubernetes resource quantity")
    try:
        number = Decimal(match[1]) * MULTIPLIERS[match[2] or ""]
    except (InvalidOperation, KeyError):
        raise CheckError("Invalid Kubernetes resource quantity") from None
    require(number.is_finite() and number >= 0, "Resource quantities must be finite and nonnegative")
    return number


def safe_text(value, private_values):
    for secret in sorted((value for value in private_values if value), key=len, reverse=True):
        value = value.replace(secret, "[REDACTED]")
    return TOKEN.sub("[REDACTED_TOKEN]", value)


def write_json(path, value, private_values=()):
    def redact(item):
        if isinstance(item, str):
            return safe_text(item, private_values)
        if isinstance(item, dict):
            return {key: redact(nested) for key, nested in item.items()}
        if isinstance(item, list):
            return [redact(nested) for nested in item]
        return item
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(redact(value), indent=2) + "\n")


class Cluster:
    def __init__(self, output, private_values):
        self.output, self.private_values = output, private_values
        self.forwards = []
        self.opener = build_opener(ProxyHandler({}))

    def kubectl(self, *args, timeout=30):
        command = ["kubectl", "--context", CONTEXT, *args]
        try:
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            raise CheckError("kubectl operation did not complete") from None
        require(result.returncode == 0, "kubectl " + args[0] + " failed: " + safe_text(result.stderr.strip()[:1200], self.private_values))
        return result.stdout

    def json(self, *args, timeout=30):
        try:
            return json.loads(self.kubectl(*args, timeout=timeout))
        except ValueError:
            raise CheckError("kubectl returned invalid JSON") from None

    def forward(self, target):
        process = subprocess.Popen(["kubectl", "--context", CONTEXT, "-n", NAMESPACE, "port-forward", target, ":8080", "--address", "127.0.0.1"],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        entry = {"target": target, "process": process, "lines": []}
        self.forwards.append(entry)
        deadline = time.monotonic() + 25
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while time.monotonic() < deadline:
                require(process.poll() is None, "Port-forward exited before becoming ready: " + target)
                if not selector.select(0.2):
                    continue
                line = process.stdout.readline()
                if not line:
                    continue
                entry["lines"].append(line)
                match = re.fullmatch(r"Forwarding from 127\.0\.0\.1:([0-9]+) -> 8080\s*", line)
                if match:
                    entry["url"] = "http://127.0.0.1:" + match[1]
                    return entry["url"]
        raise CheckError("Port-forward did not become ready: " + target)

    def transport_failure(self, path, request_id, phase, error):
        reason = error.reason if isinstance(error, URLError) and isinstance(error.reason, BaseException) else None
        record = {"at": timestamp(), "path": safe_text(path, self.private_values),
                  "requestId": safe_text(request_id, self.private_values), "phase": phase,
                  "errorType": type(error).__name__, "reasonType": type(reason).__name__ if reason is not None else None}
        # Exception text and HTTP request/response contents can contain secrets.
        # Retain only the failure phase and exception classes for diagnosis.
        with (self.output / "transport-failures.jsonl").open("a") as log:
            log.write(json.dumps(record) + "\n")
        classes = record["errorType"] + ("/" + record["reasonType"] if record["reasonType"] else "")
        return CheckError("HTTP exchange failed for " + record["path"] + " (" + phase + ": " + classes + ")")

    def call(self, base, path, expected, request_id, *, host=None, token=None, data=None, key=None):
        headers = {"X-Request-ID": request_id}
        if host:
            headers["Host"] = host
        if token:
            headers["Authorization"] = "Bearer " + token
        if key:
            headers["Idempotency-Key"] = key
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
        try:
            response = self.opener.open(Request(base.rstrip("/") + path, data=body, headers=headers), timeout=7)
        except HTTPError as error:
            response = error
        except (OSError, URLError, HTTPException) as error:
            raise self.transport_failure(path, request_id, "open", error) from None
        with response:
            require(response.status == expected, "Unexpected HTTP status for " + path + ": " + str(response.status))
            require(response.headers.get("X-Request-ID") == request_id, "Response lost request ID for " + path)
            try:
                raw = response.read((1 << 20) + 1)
            except (OSError, URLError, HTTPException) as error:
                raise self.transport_failure(path, request_id, "body", error) from None
            raw = raw.decode()
            require(len(raw.encode()) <= 1 << 20, "Oversized HTTP response for " + path)
            if path == "/metrics":
                return raw
            try:
                return json.loads(raw)
            except ValueError:
                raise CheckError("Invalid JSON response for " + path) from None

    def cleanup(self):
        failures, records = [], []
        for item in reversed(self.forwards):
            process = item["process"]
            try:
                process.terminate()
                try:
                    output, _ = process.communicate(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    output, _ = process.communicate(timeout=3)
                text = "".join(item["lines"]) + output
                name = item["target"].replace("/", "-")
                path = self.output / "port-forwards" / (name + ".log")
                path.parent.mkdir(exist_ok=True)
                path.write_text(safe_text(text, self.private_values))
                records.append({"target": item["target"], "pid": process.pid, "exitCode": process.returncode})
            except (OSError, subprocess.TimeoutExpired):
                failures.append(item["target"])
        write_json(self.output / "port-forwards.json", records)
        return failures


def deployment_snapshot(item):
    template = item.get("spec", {}).get("template", {})
    pod = template.get("spec", {})
    containers = []
    fields = ("name", "image", "imagePullPolicy", "ports", "envFrom", "securityContext", "resources", "readinessProbe", "livenessProbe")
    for container in pod.get("containers", []):
        containers.append({key: container[key] for key in fields if key in container})
    status_keys = ("observedGeneration", "replicas", "updatedReplicas", "readyReplicas", "availableReplicas", "unavailableReplicas")
    return {"metadata": {key: item.get("metadata", {}).get(key) for key in ("name", "namespace", "labels", "generation")},
            "spec": {"replicas": item["spec"].get("replicas"), "strategy": item["spec"].get("strategy"),
                     "template": {"metadata": {"labels": template.get("metadata", {}).get("labels", {}),
                                                "annotations": {"checksum/config": template.get("metadata", {}).get("annotations", {}).get("checksum/config")}},
                                  "spec": {"securityContext": pod.get("securityContext"), "automountServiceAccountToken": pod.get("automountServiceAccountToken"),
                                           "terminationGracePeriodSeconds": pod.get("terminationGracePeriodSeconds"), "containers": containers}}},
            "status": {key: item.get("status", {}).get(key) for key in status_keys}}


def validate_deployments(cluster):
    items = cluster.json("-n", NAMESPACE, "get", "deployments", "-l", "app.kubernetes.io/part-of=helmsman", "-o", "json")["items"]
    snapshots = [deployment_snapshot(item) for item in items]
    write_json(cluster.output / "deployments.json", snapshots, cluster.private_values)
    require(len(items) == 6 and {item["metadata"]["name"] for item in items} == set(SERVICES), "Expected exactly six application Deployments")
    config = {}
    for item in snapshots:
        name, spec, status = item["metadata"]["name"], item["spec"], item["status"]
        desired = 2 if name == "gateway" else 1
        require(spec["replicas"] == desired and status.get("observedGeneration", 0) >= item["metadata"]["generation"], "Deployment revision/replicas differ: " + name)
        require(all(status.get(key) == desired for key in ("updatedReplicas", "readyReplicas", "availableReplicas")), "Deployment is not fully available: " + name)
        require(spec["strategy"].get("type") == "RollingUpdate" and spec["strategy"].get("rollingUpdate", {}).get("maxUnavailable") == 0, "Unsafe rolling update: " + name)
        pod = spec["template"]["spec"]
        security = pod["securityContext"] or {}
        require(security.get("runAsNonRoot") is True and security.get("runAsUser") == 65532 and security.get("runAsGroup") == 65532 and security.get("seccompProfile", {}).get("type") == "RuntimeDefault", "Unsafe pod security: " + name)
        require(pod["automountServiceAccountToken"] is False and len(pod["containers"]) == 1, "Unexpected pod identity/containers: " + name)
        container = pod["containers"][0]
        security = container.get("securityContext", {})
        require(container.get("name") == name and security.get("allowPrivilegeEscalation") is False and security.get("readOnlyRootFilesystem") is True and security.get("capabilities", {}).get("drop") == ["ALL"], "Unsafe container security: " + name)
        for probe, path in [("readinessProbe", "/readyz"), ("livenessProbe", "/healthz")]:
            require(container.get(probe, {}).get("httpGet") == {"path": path, "port": "http", "scheme": "HTTP"} or container.get(probe, {}).get("httpGet") == {"path": path, "port": "http"}, "Unexpected HTTP probe: " + name)
        for resource in ("cpu", "memory"):
            requests = quantity(container.get("resources", {}).get("requests", {}).get(resource))
            limits = quantity(container.get("resources", {}).get("limits", {}).get(resource))
            require(0 < requests <= limits, "Missing or invalid resources: " + name)
        refs = container.get("envFrom", [])
        require([entry.get("configMapRef", {}).get("name") for entry in refs if "configMapRef" in entry] == [name], "Unexpected ConfigMap reference: " + name)
        require([entry.get("secretRef", {}).get("name") for entry in refs if "secretRef" in entry] == (["helmsman-auth"] if name == "auth" else []), "Unexpected Secret reference: " + name)
        checksum = spec["template"]["metadata"]["annotations"]["checksum/config"]
        require(isinstance(checksum, str) and bool(re.fullmatch(r"[a-f0-9]{64}", checksum)), "Missing ConfigMap rollout checksum: " + name)
        data = cluster.json("-n", NAMESPACE, "get", "configmap", name, "-o", "json").get("data", {})
        selected = {key: data.get(key) for key in ("HTTP_ADDR", "DRAIN_DELAY", "SHUTDOWN_TIMEOUT", "READ_HEADER_TIMEOUT")}
        require(selected["HTTP_ADDR"] == ":8080", "Unexpected HTTP listener: " + name)
        require(all(isinstance(selected[key], str) and re.fullmatch(r"[0-9]+s", selected[key]) for key in ("DRAIN_DELAY", "SHUTDOWN_TIMEOUT")), "Invalid lifecycle configuration: " + name)
        budget = int(selected["DRAIN_DELAY"][:-1]) + int(selected["SHUTDOWN_TIMEOUT"][:-1]) + 5
        require(pod["terminationGracePeriodSeconds"] >= budget, "Termination grace is shorter than drain/shutdown budget: " + name)
        config[name] = selected
    write_json(cluster.output / "lifecycle-config.json", config)


def pod_snapshot(item):
    metadata, status = item.get("metadata", {}), item.get("status", {})
    return {"metadata": {key: metadata.get(key) for key in ("name", "namespace", "labels", "deletionTimestamp")},
            "status": {"phase": status.get("phase"), "conditions": [{"type": value.get("type"), "status": value.get("status")} for value in status.get("conditions", [])],
                       "containerStatuses": [{key: value.get(key) for key in ("name", "ready", "restartCount", "image", "imageID")} for value in status.get("containerStatuses", [])]}}


def pod_set_problem(snapshots):
    # A terminating predecessor may still serve stale ingress routes during
    # its deliberate drain window. Do not start traced traffic until it is gone.
    if any(item["metadata"].get("deletionTimestamp") for item in snapshots):
        return "Terminating application pods remain"
    if len(snapshots) != 7 or any(item["metadata"]["namespace"] != NAMESPACE or item["metadata"]["labels"].get("app.kubernetes.io/name") not in SERVICES for item in snapshots):
        return "Expected exactly seven application pods"
    for name in SERVICES:
        matches = [item for item in snapshots if item["metadata"]["labels"].get("app.kubernetes.io/name") == name]
        if len(matches) != (2 if name == "gateway" else 1):
            return "Unexpected pod count: " + name
        for pod in matches:
            statuses = pod["status"]["containerStatuses"]
            if pod["status"]["phase"] != "Running" or len(statuses) != 1 or statuses[0]["ready"] is not True:
                return "Pod is not ready: " + name
            if not re.search(r"sha256:[a-f0-9]{64}", statuses[0].get("imageID") or ""):
                return "Actual image ID is absent: " + name
    return None


def ready_pods(cluster):
    started = time.monotonic()
    deadline = started + 45
    observations = {"timeoutSeconds": 45, "observations": []}
    last_problem = "Application pods have not been observed"
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        items = cluster.json("-n", NAMESPACE, "get", "pods", "-l", "app.kubernetes.io/part-of=helmsman", "-o", "json", timeout=min(8, remaining))["items"]
        snapshots = [pod_snapshot(item) for item in items]
        last_problem = pod_set_problem(snapshots)
        observations["observations"].append({"observedAt": timestamp(), "elapsedSeconds": round(time.monotonic() - started, 3), "problem": last_problem, "pods": snapshots})
        # Keep every observation and the last safe snapshot even on timeout.
        write_json(cluster.output / "pods.json", snapshots)
        write_json(cluster.output / "pods-observations.json", observations)
        if last_problem is None:
            return snapshots
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    raise CheckError("Application pod set did not settle within 45s: " + last_problem)


def business_flow(cluster, urls, base, host):
    run_id = uuid.uuid4().hex
    user_id, order_id = "cluster-user-" + run_id, "cluster-order-" + run_id
    key = "cluster-order-" + run_id
    def public(path, expected, **kwargs):
        return cluster.call(base, path, expected, kwargs.pop("request_id", "cluster-" + run_id), host=host, **kwargs)
    def stock():
        value = cluster.call(urls["inventory"], "/inventory/widget-1", 200, "cluster-stock-" + run_id)
        require(value.get("sku") == "widget-1" and type(value.get("quantity")) is int, "Invalid inventory response")
        return value["quantity"]
    before = stock()
    login = public("/api/login", 200, data={"username": "demo", "password": os.environ["DEMO_PASSWORD"]})
    token = login.get("token")
    require(isinstance(token, str) and bool(token), "Login returned no token")
    cluster.private_values.add(token)
    require(login.get("tokenType") == "Bearer" and login.get("expiresIn") == 900, "Unexpected login metadata")
    user = public("/api/users/user-1", 200, token=token, request_id=user_id)
    require(user == {"id": "user-1", "name": "Demo User"}, "User fixture mismatch")
    demo = public("/api/orders/order-demo", 200, token=token)
    require(demo == {"id": "order-demo", "userId": "user-1", "sku": "widget-1", "quantity": 1, "status": "CREATED", "notificationStatus": "SENT"}, "Seeded order mismatch")
    payload = {"sku": "widget-1", "quantity": 1}
    created = public("/api/orders", 201, token=token, data=payload, key=key, request_id=order_id)
    require(created.get("userId") == "user-1" and created.get("sku") == "widget-1" and created.get("quantity") == 1 and created.get("status") == "CREATED" and created.get("notificationStatus") == "SENT", "Created order is invalid")
    require(isinstance(created.get("id"), str), "Created order has no identifier")
    fetched = public("/api/orders/" + created["id"], 200, token=token)
    replay = public("/api/orders", 201, token=token, data=payload, key=key)
    conflict = public("/api/orders", 409, token=token, data={"sku": "widget-1", "quantity": 2}, key=key)
    rejected = public("/api/orders", 401, data=payload, key="rejected-" + run_id)
    after = stock()
    require(created == fetched == replay and after == before - 1, "Read/replay changed order or inventory reserved more than once")
    require(conflict.get("error", {}).get("code") == "CONFLICT" and rejected.get("error", {}).get("code") == "UNAUTHORIZED", "Conflict/auth rejection contract changed")
    result = {"runId": run_id, "userRequestId": user_id, "orderRequestId": order_id, "idempotencyKey": key, "login": {"status": 200, "tokenType": login["tokenType"], "expiresIn": login["expiresIn"]},
              "user": user, "seededOrder": demo, "createdOrder": created, "readOrder": fetched, "replayedOrder": replay, "conflict": conflict, "authRejection": rejected,
              "inventoryBefore": before, "inventoryAfter": after, "simulation": True}
    write_json(cluster.output / "business.json", result, cluster.private_values)
    return result


def metric_count(texts, service, method, route):
    total = Decimal(0)
    wanted = {"service": service, "method": method, "route": route, "status_class": "2xx"}
    for text in texts:
        for line in text.splitlines():
            # Match the last label-set brace; quoted route values contain {id}.
            match = re.fullmatch(r"http_requests_total\{(.*)\}\s+(\S+)", line)
            if not match:
                continue
            labels = dict(re.findall(r'(\w+)="([^"\\]*)"', match[1]))
            if all(labels.get(key) == value for key, value in wanted.items()):
                try:
                    value = Decimal(match[2])
                except InvalidOperation:
                    raise CheckError("Invalid business request counter") from None
                require(value.is_finite() and value >= 0, "Invalid business request counter")
                total += value
    return total


def telemetry(cluster, urls, pods, flow):
    routes = {"gateway": ("POST", "/api/orders"), "auth": ("POST", "/verify"), "users": ("GET", "/users/{id}"),
              "orders": ("POST", "/orders"), "inventory": ("POST", "/reservations"), "notifications": ("POST", "/notifications")}
    metric_paths = {}
    expected = {"gateway": ("POST", "/api/orders", flow["orderRequestId"]), "auth": ("POST", "/verify", flow["orderRequestId"]),
                "users": ("GET", "/users/{id}", flow["userRequestId"]), "orders": ("POST", "/orders", flow["orderRequestId"]),
                "inventory": ("POST", "/reservations", flow["orderRequestId"]), "notifications": ("POST", "/notifications", flow["orderRequestId"])}
    for name in SERVICES:
        matching = [pod for pod in pods if pod["metadata"]["labels"].get("app.kubernetes.io/name") == name]
        texts, events = [], []
        metric_paths[name] = []
        for pod in matching:
            pod_name = pod["metadata"]["name"]
            url = cluster.forward("pod/" + pod_name) if name == "gateway" else urls[name]
            text = cluster.call(url, "/metrics", 200, "cluster-metrics")
            require('helmsman_service_info{service="' + name + '"} 1' in text and "http_request_duration_seconds_bucket" in text, "Missing metrics: " + name)
            path = cluster.output / "metrics" / (pod_name + ".prom")
            path.parent.mkdir(exist_ok=True)
            path.write_text(safe_text(text, cluster.private_values))
            metric_paths[name].append(str(path.relative_to(cluster.output)))
            raw = cluster.kubectl("-n", NAMESPACE, "logs", pod_name, "--container", name)
            safe = safe_text(raw, cluster.private_values)
            path = cluster.output / "logs" / (pod_name + ".jsonl")
            path.parent.mkdir(exist_ok=True)
            path.write_text(safe)
            require(safe == raw, "Sensitive data appeared in service logs; saved output is redacted")
            try:
                events.extend(json.loads(line) for line in raw.splitlines() if line.strip())
            except ValueError:
                raise CheckError("Service logs are not structured JSON: " + name) from None
            texts.append(text)
        method, route, correlation = expected[name]
        require(any(isinstance(event, dict) and event.get("event") == "http_request" and event.get("method") == method and event.get("route") == route and event.get("status") == (201 if name in {"gateway", "orders", "inventory"} else 202 if name == "notifications" else 200) and event.get("requestId") == correlation for event in events), "Missing business request correlation: " + name)
        require(metric_count(texts, name, *routes[name]) >= 1, "Missing successful business metric: " + name)
        if name in {"gateway", "auth"}:
            user_method, user_route = ("GET", "/api/users/{id}") if name == "gateway" else ("POST", "/verify")
            require(any(isinstance(event, dict) and event.get("requestId") == flow["userRequestId"] and event.get("method") == user_method and event.get("route") == user_route and event.get("status") == 200 for event in events), "Missing user-read correlation: " + name)
    write_json(cluster.output / "metrics-index.json", metric_paths)


def cpu_metrics(cluster, pods):
    expected = {pod["metadata"]["name"]: pod["metadata"]["labels"]["app.kubernetes.io/name"] for pod in pods}
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            response = cluster.json("get", "--raw", "/apis/metrics.k8s.io/v1beta1/namespaces/helmsman/pods", timeout=min(8, max(0.1, deadline - time.monotonic())))
            observed = {item["metadata"]["name"]: item for item in response.get("items", []) if item.get("metadata", {}).get("name") in expected}
            selected = {"apiVersion": response.get("apiVersion"), "kind": response.get("kind"), "items": list(observed.values())}
            write_json(cluster.output / "cpu-metrics-last.json", selected)
            if set(observed) == set(expected):
                for name, item in observed.items():
                    containers = item.get("containers", [])
                    require(len(containers) == 1 and containers[0].get("name") == expected[name], "Unexpected CPU metric container")
                    quantity(containers[0].get("usage", {}).get("cpu"))
                    quantity(containers[0].get("usage", {}).get("memory"))
                write_json(cluster.output / "cpu-metrics.json", selected)
                return
        except CheckError:
            pass
        time.sleep(min(2, max(0, deadline - time.monotonic())))
    raise CheckError("CPU/memory metrics were not available and valid for every application pod within 90s")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8088")
    parser.add_argument("--host", default="helmsman.local")
    args = parser.parse_args()
    require(not args.output.exists(), "Refusing to overwrite cluster evidence; choose a fresh output directory")
    args.output.mkdir(parents=True)
    private_values = {os.environ.get("DEMO_PASSWORD", ""), os.environ.get("AUTH_SIGNING_KEY", "")}
    result = {"status": "failed", "startedAt": timestamp(), "context": CONTEXT, "namespace": NAMESPACE,
              "workload": "low-rate functional ingress and private service checks; no throughput measurement",
              "scriptSha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    cluster = Cluster(args.output, private_values)
    try:
        kubeconfig = os.environ.get("KUBECONFIG")
        require(bool(kubeconfig) and Path(kubeconfig).is_file(), "An explicit KUBECONFIG file is required")
        require(bool(os.environ.get("DEMO_PASSWORD")), "DEMO_PASSWORD is required")
        url = urlsplit(args.base_url)
        require(url.scheme in {"http", "https"} and url.hostname and not url.username and not url.password and not url.query and not url.fragment and url.path in {"", "/"}, "Invalid ingress base URL")
        require(bool(re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?", args.host)), "Invalid ingress Host header")
        result.update(baseURL=args.base_url, host=args.host)
        require(cluster.kubectl("config", "current-context").strip() == CONTEXT, "KUBECONFIG must select kind-helmsman")
        validate_deployments(cluster)
        pods = ready_pods(cluster)
        print("PASS: six application Deployments, seven ready pods, image IDs and workload configuration", flush=True)
        urls = {name: cluster.forward("service/" + name) for name in SERVICES}
        probes = {}
        for name, base in urls.items():
            probes[name] = {path: cluster.call(base, path, 200, "cluster-probes") for path in ("/healthz", "/readyz")}
            require(probes[name]["/healthz"] == {"status": "ok"} and probes[name]["/readyz"] == {"status": "ready"}, "Unexpected operational probes: " + name)
            cluster.call(base, "/metrics", 200, "cluster-probes")
        write_json(args.output / "probes.json", probes)
        flow = business_flow(cluster, urls, args.base_url, args.host)
        print("PASS: ingress login/read/order creation/replay/conflict/auth rejection and one stock decrement", flush=True)
        telemetry(cluster, urls, pods, flow)
        cpu_metrics(cluster, pods)
        print("PASS: business metrics, safe correlated logs, CPU/memory metrics for every application pod", flush=True)
        result["status"] = "passed"
    except Exception as error:
        result["error"] = safe_text(type(error).__name__ + ": " + str(error), private_values)
    finally:
        result["cleanupFailures"] = cluster.cleanup()
        if result["cleanupFailures"]:
            result["status"] = "failed"
        result["completedAt"] = timestamp()
        write_json(args.output / "result.json", result, private_values)
    require(result["status"] == "passed", result.get("error", "Port-forward cleanup failed"))
    print("PASS: local Kubernetes functional checkpoint; evidence saved to " + str(args.output))


if __name__ == "__main__":
    def interrupted(*_):
        raise CheckError("Cluster verification interrupted")
    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except (CheckError, OSError, ValueError) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        sys.exit(1)
