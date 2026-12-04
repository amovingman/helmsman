#!/usr/bin/env python3
"""Run measured images through lifecycle and existing six-service checks.

Only explicitly created containers/network are removed. Runtime inspection is
limited to state/user/ports; full container inspection would expose test secrets.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import struct
import subprocess
import sys
import tarfile
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


SERVICES = ("gateway", "auth", "users", "orders", "inventory", "notifications")
TOKEN = re.compile(r"v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


class CheckError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise CheckError(message)


def timestamp():
    return datetime.now(timezone.utc).isoformat()


class Docker:
    def run(self, *args, binary=False, timeout=45, combined=False):
        try:
            result = subprocess.run(["docker", *args], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT if combined else subprocess.PIPE,
                                    text=not binary, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise CheckError("Docker " + args[0] + " could not complete") from None
        if result.returncode:
            diagnostic = (result.stderr or b"").decode(errors="replace") if binary else (result.stderr or "")
            for index, item in enumerate(args[:-1]):
                if item in {"--env", "-e"}:
                    value = args[index + 1].partition("=")[2]
                    if value:
                        diagnostic = diagnostic.replace(value, "[REDACTED]")
            diagnostic = TOKEN.sub("[REDACTED_TOKEN]", diagnostic)
            raise CheckError("Docker " + args[0] + " failed (exit " + str(result.returncode) + "): " + diagnostic[:1200])
        return result.stdout


def load_measurements(path, mode):
    data = json.loads(Path(path).read_text())
    require(data.get("mode") == mode and bool(data.get("completedAt")), "Incomplete or wrong-mode image measurements")
    require(data.get("status") not in {"failed", "incomplete"}, "Image measurement phase did not complete successfully")
    platform = data.get("platform", "").split("/")
    require(len(platform) >= 2 and platform[0] == "linux" and platform[1] in {"arm64", "amd64"}, "Unsupported measurement platform")
    images = data.get("images", [])
    require(len(images) == 6 and {image.get("service") for image in images} == set(SERVICES), "Measurements must contain exactly the six services")
    for image in images:
        require(bool(re.fullmatch(r"sha256:[a-f0-9]{64}", image.get("id", ""))), "Image identity must be an immutable SHA-256 ID")
        require(image.get("os") == "linux" and image.get("architecture") == platform[1], "Image architecture does not match measured platform")
        require(isinstance(image.get("sizeBytes"), int) and image["sizeBytes"] > 0, "Image has no measured byte size")
        if mode == "distroless":
            require(image.get("configUser") == "65532:65532", "Distroless image is not configured with non-root UID/GID")
    return {image["service"]: image for image in images}


def resolve_run_references(docker, images, measurement_root, platform):
    """Keep selected-platform IDs for evidence, but run immutable index refs.

    Docker's containerd store can report a selected child manifest as .Id even
    though container creation needs the stored index digest. A classic store
    without RepoDigests instead uses its directly runnable config image ID.
    Neither path trusts a mutable tag: inspect the chosen immutable reference
    for the exact platform and require the original measured identity.
    """
    resolved = {}
    root = Path(measurement_root).resolve()
    for name, image in images.items():
        reference = image["id"]
        if image.get("rawInspection"):
            inspection_path = (root / image["rawInspection"]).resolve()
            try:
                inspection_path.relative_to(root)
            except ValueError:
                raise CheckError("Raw image inspection is outside the measurement directory") from None
            inspection = json.loads(inspection_path.read_text())
            if isinstance(inspection, list):
                require(len(inspection) == 1, "Raw image inspection must describe one image")
                inspection = inspection[0]
            require(inspection.get("Id") == image["id"] and inspection.get("Os") == image["os"] and inspection.get("Architecture") == image["architecture"],
                    "Raw inspection does not match the measured platform image")
            digests = inspection.get("RepoDigests") or []
            if digests:
                require(all(isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*@sha256:[a-f0-9]{64}", value) for value in digests),
                        "Raw inspection has an invalid immutable repository digest")
                reference = sorted(digests)[0]
        inspection_method = "platform-selected"
        try:
            inspection_output = docker.run("image", "inspect", "--platform", platform, "--format", "{{json .}}", reference)
        except CheckError as error:
            # Docker 28 has no inspect --platform flag. Its native selection is
            # usable only when it still resolves to the exact measured image.
            if not re.search(r"(?:^|\n|: )unknown flag: --platform(?:\r?\n|$)", str(error)):
                raise
            inspection_output = docker.run("image", "inspect", "--format", "{{json .}}", reference)
            inspection_method = "native-verified"
        verified = json.loads(inspection_output)
        require(verified.get("Id") == image["id"] and verified.get("Os") == image["os"] and verified.get("Architecture") == image["architecture"],
                "Immutable run reference does not resolve to the measured platform image")
        resolved[name] = dict(image, runReference=reference, runPlatform=platform, referenceVerifiedAt=timestamp(),
                              runInspectionMethod=inspection_method)
    return resolved


def rewrite_dependency_urls(overrides, services):
    result = dict(overrides)
    for key, value in overrides.items():
        if key.endswith("_URL"):
            # A stopped container's published port may be reused by a later
            # scenario, so resolve against the newest matching service.
            for service in reversed(services):
                if getattr(service, "url", None) == value:
                    result[key] = "http://" + getattr(service, "container_name", service.name) + ":8080"
                    break
    return result


def redacted_events(events, private_values):
    changed = False

    def redact(value, key=""):
        nonlocal changed
        if key.lower() in {"password", "token", "authorization", "signingkey", "auth_signing_key", "demo_password"}:
            changed = True
            return "[REDACTED]"
        if isinstance(value, str):
            original = value
            for secret in private_values:
                if secret:
                    value = value.replace(secret, "[REDACTED]")
            value = TOKEN.sub("[REDACTED_TOKEN]", value)
            changed = changed or value != original
            return value
        if isinstance(value, dict):
            return {name: redact(item, name) for name, item in value.items()}
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value

    return redact(events), changed


def is_static_elf(data):
    if len(data) < 64 or data[:5] != b"\x7fELF\x02" or data[5] not in {1, 2}:
        return False
    endian = "<" if data[5] == 1 else ">"
    offset = struct.unpack_from(endian + "Q", data, 32)[0]
    entry_size, count = struct.unpack_from(endian + "HH", data, 54)
    if entry_size < 4 or offset + entry_size * count > len(data):
        return False
    return all(struct.unpack_from(endian + "I", data, offset + entry_size * index)[0] != 3 for index in range(count))


def bounded_listing(docker, *args):
    for _ in range(2):
        try:
            return docker.run(*args, timeout=5)
        except CheckError:
            pass
    raise CheckError("Docker ownership verification could not complete")


def find_owned_containers(docker, names, run_id):
    expected = set(names)
    raw = bounded_listing(docker, "container", "ls", "--all", "--no-trunc", "--filter",
                          "label=io.helmsman.container-check=" + run_id, "--format", "{{.ID}} {{.Names}}")
    found = {}
    for line in raw.splitlines():
        fields = line.split()
        if len(fields) != 2 or fields[1] not in expected:
            continue
        require(bool(re.fullmatch(r"[a-f0-9]{64}", fields[0])), "Owned container lookup returned an invalid identity")
        require(fields[1] not in found, "Owned container lookup returned duplicate names")
        found[fields[1]] = fields[0]
    return found


def owns_network(docker, name, run_id):
    raw = bounded_listing(docker, "network", "ls", "--filter", "label=io.helmsman.container-check=" + run_id,
                          "--format", "{{.Name}}")
    return name in raw.splitlines()


def cleanup_owned(docker, ids, network, run_id=None, pending_names=()):
    failures = []
    remove_ids = list(ids)
    if run_id and pending_names:
        try:
            remove_ids.extend(find_owned_containers(docker, pending_names, run_id).values())
        except CheckError:
            failures.append("pending container ownership check failed")
    for container_id in dict.fromkeys(remove_ids):
        try:
            docker.run("rm", "-f", container_id)
        except CheckError:
            failures.append("container removal failed")
    try:
        if run_id is None or owns_network(docker, network, run_id):
            docker.run("network", "rm", network)
    except CheckError:
        failures.append("network removal failed")
    return failures


class ProcessState:
    def __init__(self, service):
        self.service = service
        self.pid = 0
        self.returncode = None

    def poll(self):
        state = self.service.state()
        if state.get("Running"):
            if state.get("Pid", 0) > 0:
                self.pid = state["Pid"]
            return None
        self.returncode = state.get("ExitCode")
        return self.returncode


class DockerService:
    def __init__(self, harness, root, name, overrides):
        self.harness, self.name = harness, name
        self.container_name = "hm-" + harness.run_id + "-" + name + "-" + str(len(harness.services))
        self.container_id, self.url = None, None
        self.process = ProcessState(self)
        self.private_values = [value for key, value in overrides.items() if key in {"AUTH_SIGNING_KEY", "DEMO_PASSWORD"}]
        self.last_events = []
        harness.services.append(self)
        env = {"HTTP_ADDR": ":8080", "DRAIN_DELAY": "0s", "SHUTDOWN_TIMEOUT": "3s", "READ_HEADER_TIMEOUT": "5s"}
        env.update(rewrite_dependency_urls(overrides, harness.services))
        env["HTTP_ADDR"] = ":8080"
        args = ["create", "--platform", harness.images[name]["runPlatform"], "--name", self.container_name, "--label", "io.helmsman.container-check=" + harness.run_id,
                "--network", harness.network, "--publish", "127.0.0.1:0:8080"]
        if harness.mode == "distroless":
            args += ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges=true"]
        for key, value in env.items():
            args += ["--env", key + "=" + value]
        args.append(harness.images[name]["runReference"])
        # A daemon may create the object even if the client times out before it
        # receives the ID. Keep the exact expected name before making the call.
        harness.pending_names.add(self.container_name)
        created_id = harness.docker.run(*args).strip()
        require(bool(re.fullmatch(r"[a-f0-9]{64}", created_id)), "Docker returned an invalid container ID")
        self.container_id = created_id
        harness.ids.append(self.container_id)
        harness.pending_names.discard(self.container_name)
        harness.docker.run("start", self.container_id)
        self.process.poll()
        published = harness.docker.run("port", self.container_id, "8080/tcp").strip()
        require(bool(re.fullmatch(r"127\.0\.0\.1:[0-9]+", published)), "Port is not bound exclusively to host loopback")
        self.url = "http://" + published

    def state(self):
        require(self.container_id is not None, "Container was not created")
        return json.loads(self.harness.docker.run("inspect", "--format", "{{json .State}}", self.container_id))

    def wait_ready(self):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            require(self.process.poll() is None, self.name + " exited before readiness")
            try:
                status, body = self.harness.get(self, "/readyz")
                if status == 200 and json.loads(body).get("status") == "ready":
                    return
            except (OSError, URLError):
                pass
            time.sleep(0.05)
        raise CheckError(self.name + " did not become ready")

    def snapshot(self):
        if self.container_id is None:
            return self.last_events
        raw = self.harness.docker.run("logs", self.container_id, combined=True)
        events = []
        for line in raw.splitlines():
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                value = {"event": "invalid_log"}
            if not isinstance(value, dict):
                value = {"event": "invalid_log"}
            events.append(value)
        self.last_events = events
        return events

    def stop(self):
        if self.process.poll() is None:
            self.harness.docker.run("stop", "--time", "5", self.container_id, timeout=12)
        self.process.poll()
        self.snapshot()
        return self.process.returncode


class Harness:
    def __init__(self, images, mode, output, docker=None):
        self.images, self.mode, self.output = images, mode, output
        self.docker = docker or Docker()
        self.run_id = uuid.uuid4().hex[:12]
        self.network = "helmsman-check-" + self.run_id
        self.services, self.ids = [], []
        self.pending_names = set()
        self.opener = build_opener(ProxyHandler({}))
        self.lifecycle_results = []
        try:
            self.docker.run("network", "create", "--label", "io.helmsman.container-check=" + self.run_id, self.network)
        except CheckError as error:
            # __init__ has not returned, so main cannot hold this harness yet.
            error.cleanup_failures = cleanup_owned(self.docker, [], self.network, run_id=self.run_id)
            error.cleanup_network = self.network
            raise

    def make_service(self, root, name, overrides):
        return DockerService(self, root, name, overrides)

    def get(self, service, path):
        request = Request(service.url + path, headers={"X-Request-ID": "container-lifecycle"})
        try:
            response = self.opener.open(request, timeout=1)
        except HTTPError as error:
            response = error
        with response:
            require(response.headers.get("X-Request-ID") == "container-lifecycle", "Lifecycle response lost request ID")
            return response.status, response.read().decode()

    def inspect_runtime(self, service):
        result = {"configuredUser": self.docker.run("inspect", "--format", "{{.Config.User}}", service.container_id).strip()}
        if self.mode != "distroless":
            included = sorted(self.docker.run("exec", service.container_id, "/usr/bin/find", "/src", "-type", "f").splitlines())
            expected = sorted("/src/" + name for name in self.images[service.name]["expectedSourceFiles"])
            result["includedSourceFiles"] = included
            (self.output / ("source-files-" + service.name + ".json")).write_text(json.dumps(included, indent=2) + "\n")
            require(included == expected, "Naive image source files differ from the measured production allowlist")
            return result
        require(result["configuredUser"] == "65532:65532", "Runtime user differs from the required non-root identity")
        top = self.docker.run("top", service.container_id, "-eo", "uid,pid,comm")
        rows = [line.split() for line in top.splitlines()[1:] if line.strip()]
        require(bool(rows) and all(row[0] == "65532" for row in rows), "Effective process UID is not non-root65532")
        result["processes"] = [{"uid": int(row[0]), "pid": int(row[1]), "command": row[2]} for row in rows]
        archive = self.docker.run("export", service.container_id, binary=True, timeout=60)
        with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
            members = {item.name.lstrip("./"): item for item in stream.getmembers()}
            forbidden = {"bin/sh", "bin/bash", "usr/bin/sh", "usr/bin/bash", "bin/busybox", "usr/bin/busybox"}
            require(not forbidden.intersection(members), "Distroless runtime contains a shell")
            certificate = members.get("etc/ssl/certs/ca-certificates.crt")
            require(certificate is not None and certificate.isfile(), "Runtime has no CA certificate bundle")
            pem = stream.extractfile(certificate).read().decode()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cadata=pem)
            require(len(context.get_ca_certs()) > 0, "Runtime CA bundle has no usable roots")
            binary = members.get("app/service")
            require(binary is not None and binary.isfile(), "Runtime binary is absent")
            data = stream.extractfile(binary).read()
            require(is_static_elf(data), "Runtime binary is not a static ELF executable")
            result.update({"caCertificates": len(context.get_ca_certs()), "shellAbsent": True,
                           "staticELF": True, "binarySha256": hashlib.sha256(data).hexdigest()})
        return result

    def lifecycle(self, root):
        for name in SERVICES:
            overrides = {"DRAIN_DELAY": "2s"}
            if name == "auth":
                overrides.update(AUTH_SIGNING_KEY=secrets.token_hex(32), DEMO_PASSWORD=secrets.token_urlsafe(24))
            service = self.make_service(root, name, overrides)
            service.wait_ready()
            runtime = self.inspect_runtime(service)
            probes = {}
            for path in ["/healthz", "/readyz", "/metrics"]:
                status, body = self.get(service, path)
                require(status == 200, name + " operational endpoint failed")
                probes[path] = {"status": status, "body": body}
            self.docker.run("kill", "--signal", "TERM", service.container_id)
            deadline = time.monotonic() + 1.5
            withdrew = False
            while time.monotonic() < deadline:
                status, body = self.get(service, "/readyz")
                if status == 503:
                    require(json.loads(body)["error"]["code"] == "NOT_READY", "Unexpected draining response")
                    withdrew = True
                    break
                time.sleep(0.01)
            require(withdrew, name + " did not withdraw readiness during drain")
            require(self.get(service, "/healthz")[0] == 200 and self.get(service, "/metrics")[0] == 200, "Operational endpoints disappeared during drain")
            deadline = time.monotonic() + 8
            while service.process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            require(service.process.returncode == 0, name + " did not exit cleanly after SIGTERM")
            self.lifecycle_results.append({"service": name, "imageId": self.images[name]["id"], "runReference": self.images[name]["runReference"], "platform": self.images[name]["runPlatform"], "containerId": service.container_id,
                                           "pidInEngineVM": service.process.pid, "probes": probes, "runtime": runtime,
                                           "readinessWithdrew": True, "exitCode": service.process.returncode})
            print("PASS: " + self.mode + " " + name + " health/readiness/metrics, drain, SIGTERM and runtime checks")

    def recover_pending(self):
        if not self.pending_names:
            return []
        try:
            recovered = find_owned_containers(self.docker, self.pending_names, self.run_id)
        except CheckError:
            return ["pending container identity recovery failed"]
        for service in self.services:
            if service.container_name in recovered and service.container_id is None:
                service.container_id = recovered[service.container_name]
                self.ids.append(service.container_id)
        self.pending_names.clear()
        return []

    def persist(self):
        containers, privacy_failures = [], []
        logs = self.output / "containers"
        logs.mkdir(exist_ok=True)
        # A credential generated for auth can be exposed by a different service;
        # sanitize every saved log against every secret generated for this run.
        private_values = {value for service in self.services for value in service.private_values}
        for index, service in enumerate(self.services):
            if service.container_id is None:
                continue
            safe, redacted = redacted_events(service.snapshot(), private_values)
            if redacted:
                privacy_failures.append(service.name)
            (logs / (str(index) + "-" + service.name + ".jsonl")).write_text("".join(json.dumps(event) + "\n" for event in safe))
            state = service.state()
            if service.process.pid == 0 and state.get("Pid", 0) > 0:
                service.process.pid = state["Pid"]
            containers.append({"service": service.name, "containerId": service.container_id, "imageId": self.images[service.name]["id"], "runReference": self.images[service.name]["runReference"], "platform": self.images[service.name]["runPlatform"],
                               "hostURL": service.url, "pidInEngineVM": service.process.pid, "running": state.get("Running"),
                               "exitCode": state.get("ExitCode"), "oomKilled": state.get("OOMKilled"), "logsRedacted": redacted})
        (self.output / "containers.json").write_text(json.dumps(containers, indent=2) + "\n")
        (self.output / "lifecycle.json").write_text(json.dumps(self.lifecycle_results, indent=2) + "\n")
        require(not privacy_failures, "Sensitive runtime data appeared in service logs; saved logs were redacted")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["naive", "distroless"], required=True)
    parser.add_argument("--measurements", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    require(not args.output.exists() or not any(args.output.iterdir()), "Refusing to overwrite existing container evidence")
    measurement_file = args.measurements / ("images-" + args.mode + ".json")
    images = load_measurements(measurement_file, args.mode)
    measurement_data = json.loads(measurement_file.read_text())
    source_files = measurement_data.get("source", {}).get("files")
    require(isinstance(source_files, dict) and bool(source_files), "Measured production source allowlist is absent")
    require(all(not Path(name).is_absolute() and ".." not in Path(name).parts for name in source_files), "Invalid production source path")
    images = {name: dict(image, expectedSourceFiles=sorted(source_files)) for name, image in images.items()}
    args.output.mkdir(parents=True, exist_ok=True)
    root = Path(__file__).resolve().parent.parent
    result = {"mode": args.mode, "startedAt": timestamp(), "status": "failed", "pidScope": "Docker engine VM",
              "measurementFile": str(measurement_file), "platform": measurement_data["platform"]}
    harness = None
    problem = None
    prior_evidence = os.environ.get("HELMSMAN_EVIDENCE_DIR")
    try:
        docker = Docker()
        images = resolve_run_references(docker, images, args.measurements, measurement_data["platform"])
        result["verifiedImages"] = [{"service": name, "platformImageId": image["id"], "runReference": image["runReference"], "verifiedAt": image["referenceVerifiedAt"], "inspectionMethod": image["runInspectionMethod"]} for name, image in images.items()]
        harness = Harness(images, args.mode, args.output, docker=docker)
        harness.lifecycle(root)
        spec = importlib.util.spec_from_file_location("helmsman_container_flow", root / "scripts/smoke-six-flow.py")
        flow = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(flow)
        flow.Service = harness.make_service
        os.environ["HELMSMAN_EVIDENCE_DIR"] = str((args.output / "business").resolve())
        flow.run_scenario(False)
        flow.run_scenario(True)
        result["status"] = "passed"
    except Exception as error:
        problem = type(error).__name__ + ": " + str(error)
        result["error"] = problem
        if hasattr(error, "cleanup_failures"):
            result["cleanupFailures"] = error.cleanup_failures
            result["initializationNetwork"] = error.cleanup_network
    finally:
        if prior_evidence is None:
            os.environ.pop("HELMSMAN_EVIDENCE_DIR", None)
        else:
            os.environ["HELMSMAN_EVIDENCE_DIR"] = prior_evidence
        if harness is not None:
            recovery_failures = harness.recover_pending()
            try:
                harness.persist()
            except Exception as error:
                result["status"] = "failed"
                result["captureError"] = type(error).__name__
                problem = problem or "Container evidence capture failed"
            failures = recovery_failures + cleanup_owned(harness.docker, harness.ids, harness.network,
                                                        run_id=harness.run_id, pending_names=harness.pending_names)
            result["cleanupFailures"] = failures
            if failures:
                result["status"] = "failed"
                problem = problem or "Container cleanup failed"
        result["completedAt"] = timestamp()
        (args.output / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    if problem:
        raise CheckError(problem)
    print("PASS: " + args.mode + " six image lifecycles and both six-container business scenarios")


if __name__ == "__main__":
    try:
        main()
    except (CheckError, OSError, ValueError) as error:
        print("FAIL: " + str(error), file=sys.stderr)
        sys.exit(1)
