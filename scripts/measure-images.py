#!/usr/bin/env python3
"""Build ordered image pairs and retain Docker-reported sizes as evidence."""
import argparse
from contextlib import contextmanager
import csv
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import uuid
from urllib.parse import urlencode, urlparse, unquote


SERVICES = ("gateway", "auth", "users", "orders", "inventory", "notifications")
ROOT = Path(__file__).resolve().parent.parent
SIZE_DEFINITION = "Docker-reported image bytes (.Size); not registry transfer size or unique disk usage"
INFO_FORMAT = '{"serverOs":{{json .OSType}},"serverArchitecture":{{json .Architecture}},"cpus":{{json .NCPU}},"memoryBytes":{{json .MemTotal}},"storageDriver":{{json .Driver}},"driverStatus":{{json .DriverStatus}},"daemonId":{{json .ID}}}'


class MeasurementError(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise MeasurementError("Cannot read measurement JSON: " + str(path)) from error


def production_source(root):
    paths = [root / "go.mod"]
    if (root / "go.sum").exists():
        paths.append(root / "go.sum")
    for directory in ["internal", "services"]:
        paths.extend(path for path in (root / directory).rglob("*.go") if not path.name.endswith("_test.go"))
    try:
        files = {path.relative_to(root).as_posix(): digest(path.read_bytes()) for path in sorted(paths)}
    except OSError as error:
        raise MeasurementError("Production source is unavailable") from error
    return {"files": files, "fingerprint": digest(json.dumps(files, sort_keys=True).encode())}


def source_state(root):
    state = production_source(root)
    try:
        state["gitSha"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()
        state["dirty"] = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=root, text=True))
    except subprocess.CalledProcessError as error:
        raise MeasurementError("A committed Git HEAD is required; working-tree changes are recorded separately") from error
    return state


class Docker:
    def __init__(self, root):
        self.root = root

    def capture(self, args):
        try:
            result = subprocess.run(args, cwd=self.root, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise MeasurementError("Unable to run " + " ".join(args[:3])) from error
        if result.returncode:
            raise MeasurementError("Command failed: " + " ".join(args[:3]) + "; " + result.stderr.strip())
        return result.stdout

    def logged(self, args, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as output:
            try:
                result = subprocess.run(args, cwd=self.root, stdout=output, stderr=subprocess.STDOUT, timeout=1800)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise MeasurementError("Command interrupted; inspect " + str(path)) from error
        if result.returncode:
            raise MeasurementError("Command exited " + str(result.returncode) + "; inspect " + str(path))

    def image_list(self, reference):
        # Use only a filtered image-list response. Full daemon listings could
        # disclose unrelated repository names and are unnecessary evidence.
        if os.environ.get("DOCKER_CONTEXT"):
            endpoint = json.loads(self.capture(["docker", "context", "inspect", os.environ["DOCKER_CONTEXT"], "--format", "{{json .Endpoints.docker.Host}} "]))
        elif os.environ.get("DOCKER_HOST"):
            endpoint = os.environ["DOCKER_HOST"]
        else:
            endpoint = json.loads(self.capture(["docker", "context", "inspect", "--format", "{{json .Endpoints.docker.Host}} "]))
        parsed = urlparse(endpoint)
        if parsed.scheme != "unix":
            return None
        connection = UnixConnection(unquote(parsed.path))
        query = urlencode({"manifests": "true", "filters": json.dumps({"reference": [reference]})})
        try:
            connection.request("GET", "/images/json?" + query)
            response = connection.getresponse()
            body = response.read(10 << 20)
            if response.status != 200:
                raise MeasurementError("Filtered Docker image-list API returned HTTP " + str(response.status))
            return json.loads(body)
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise MeasurementError("Unable to read filtered Docker image-list API") from error
        finally:
            connection.close()


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=60)
        self.socket_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


@contextmanager
def run_lock(output):
    output.mkdir(parents=True, exist_ok=True)
    lock = output / ".measurement.lock"
    try:
        stream = lock.open("x")
    except FileExistsError as error:
        raise MeasurementError("Another measurement or an interrupted run owns " + str(lock)) from error
    try:
        stream.write(now() + "\n")
        stream.close()
        yield
    finally:
        lock.unlink(missing_ok=True)


def validate_platform(platform):
    if platform not in ("linux/arm64", "linux/amd64"):
        raise MeasurementError("Choose an explicit supported platform: linux/arm64 or linux/amd64")


def validate_bases(bases):
    if not isinstance(bases, dict) or set(bases) != {"go", "runtime"}:
        raise MeasurementError("Base lock must contain exactly go and runtime references")
    for reference in bases.values():
        if not isinstance(reference, str) or not re.fullmatch(r"[^\s@]+@sha256:[a-f0-9]{64}", reference):
            raise MeasurementError("Both base images must be pinned by SHA-256 digest")


def inspect_image(docker, reference, platform, path):
    method = "explicit-platform"
    try:
        raw = docker.capture(["docker", "image", "inspect", "--platform", platform, reference])
    except MeasurementError as error:
        # Docker 28 lacks this CLI flag. Fall back only for its exact flag
        # error, never for connection, authorization, or image lookup errors.
        first_line = str(error).partition("\n")[0].rstrip("\r")
        if first_line not in {"unknown flag: --platform", "Command failed: docker image inspect; unknown flag: --platform"}:
            raise
        raw = docker.capture(["docker", "image", "inspect", reference])
        method = "validated-fallback"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw if raw.endswith("\n") else raw + "\n")
    try:
        values = json.loads(raw)
        if not isinstance(values, list) or len(values) != 1:
            raise ValueError("expected one image")
        image = values[0]
        size = image["Size"]
        if type(size) is not int or size <= 0:
            raise ValueError("expected positive exact image bytes")
        if image["Os"] != "linux" or image["Architecture"] != platform.split("/")[1]:
            raise ValueError("inspected image does not match requested platform")
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", image["Id"]):
            raise ValueError("missing immutable image ID")
    except (ValueError, TypeError, KeyError) as error:
        raise MeasurementError("Invalid image inspection for " + reference + ": " + str(error)) from error
    return image, method


def image_list_sizes(docker, reference, image_id, platform, path):
    values = docker.image_list(reference)
    if values is None:
        return {"dockerImagesBytes": None, "unpackedBytes": None, "imageListUnavailable": "Filtered image-list API measurement requires a Unix-socket Docker endpoint"}
    write_json(path, values)
    if not isinstance(values, list) or len(values) != 1:
        raise MeasurementError("Filtered image list must identify exactly one built image")
    summary = values[0]
    if summary.get("Id") != image_id and reference not in (summary.get("RepoTags") or []):
        raise MeasurementError("Filtered image-list identity does not match the measured tag/ID")
    total = summary.get("Size")
    if type(total) is not int or total <= 0:
        raise MeasurementError("Docker image-list Size must be positive exact bytes")
    unpacked = None
    for manifest in summary.get("Manifests") or []:
        data = manifest.get("ImageData") or {}
        selected = data.get("Platform") or (manifest.get("Descriptor") or {}).get("platform") or {}
        os_name = selected.get("os", selected.get("OS"))
        architecture = selected.get("architecture", selected.get("Architecture"))
        if manifest.get("Available") and os_name == "linux" and architecture == platform.split("/")[1]:
            value = (data.get("Size") or {}).get("Unpacked")
            if type(value) is int and value > 0:
                if unpacked is not None:
                    raise MeasurementError("More than one available platform image matched unpacked size")
                unpacked = value
    return {"dockerImagesBytes": total, "unpackedBytes": unpacked}


def environment(docker, output, mode):
    try:
        version = json.loads(docker.capture(["docker", "version", "--format", "{{json .}} "]))
        info = json.loads(docker.capture(["docker", "info", "--format", INFO_FORMAT]))
    except ValueError as error:
        raise MeasurementError("Docker version/info did not return JSON") from error
    selected = {"serverVersion": (version.get("Server") or {}).get("Version"), "daemonId": info.get("daemonId"), "storageDriver": info.get("storageDriver"), "driverStatus": info.get("driverStatus"), "serverOs": info.get("serverOs"), "serverArchitecture": info.get("serverArchitecture")}
    if selected["serverOs"] != "linux" or not selected["daemonId"] or not selected["storageDriver"] or not selected["serverVersion"]:
        raise MeasurementError("A running Linux Docker daemon with identifiable storage is required")
    write_json(output / "environment" / (mode + "-docker-version.json"), version)
    write_json(output / "environment" / (mode + "-docker-info.json"), info)
    return {"dockerVersion": version, "dockerInfo": info, "engineFingerprint": digest(json.dumps(selected, sort_keys=True).encode())}


def validate_record(record, mode):
    if record.get("mode") != mode or record.get("status") != "complete" or not record.get("completedAt"):
        raise MeasurementError(mode + " measurements must be complete before continuing")
    validate_platform(record.get("platform"))
    validate_bases(record.get("baseImages"))
    source = record.get("source") or {}
    files = source.get("files")
    if not isinstance(files, dict) or not files or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value) for value in files.values()):
        raise MeasurementError("Complete production source fingerprints are required")
    if source.get("fingerprint") != digest(json.dumps(files, sort_keys=True).encode()) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", source.get("gitSha", "")):
        raise MeasurementError("Source revision/fingerprint evidence is invalid")
    for value, name in [(record.get("dockerignoreSha256"), ".dockerignore hash"), ((record.get("environment") or {}).get("engineFingerprint"), "Docker engine fingerprint")]:
        if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
            raise MeasurementError("Missing or invalid " + name)
    images = record.get("images", [])
    if len(images) != len(SERVICES) or {item.get("service") for item in images} != set(SERVICES):
        raise MeasurementError(mode + " needs exactly one measured image for each of the six services")
    for image in images:
        if type(image.get("sizeBytes")) is not int or image["sizeBytes"] <= 0:
            raise MeasurementError("Image sizes must be positive exact integer bytes")
        for field in ["dockerImagesBytes", "unpackedBytes"]:
            if image.get(field) is not None and (type(image[field]) is not int or image[field] <= 0):
                raise MeasurementError("Optional size metrics must be positive exact bytes when available")
        if image.get("os") != "linux" or image.get("architecture") != record["platform"].split("/")[1]:
            raise MeasurementError("Mixed image platforms cannot be compared")
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", image.get("id", "")):
            raise MeasurementError("Every measured image needs its immutable ID")


def validate_pair(naive, final):
    validate_record(naive, "naive")
    validate_record(final, "distroless")
    for field in ["platform", "baseImages", "dockerignoreSha256"]:
        if naive.get(field) != final.get(field):
            raise MeasurementError("Comparison changed " + field)
    for field in ["gitSha", "fingerprint", "files"]:
        if naive.get("source", {}).get(field) != final.get("source", {}).get(field):
            raise MeasurementError("Comparison changed source " + field)
    if naive.get("environment", {}).get("engineFingerprint") != final.get("environment", {}).get("engineFingerprint"):
        raise MeasurementError("Comparison changed Docker daemon/version/storage semantics")
    if final["startedAt"] < naive["completedAt"]:
        raise MeasurementError("Final builds must start after all naive sizes are recorded")


def assert_build_inputs(root, source, rules, definitions, definition_hashes):
    current = source_state(root)
    if any(current[field] != source[field] for field in ["gitSha", "fingerprint", "files"]):
        raise MeasurementError("Source revision or production files changed during measurement")
    try:
        if digest((root / ".dockerignore").read_bytes()) != rules:
            raise MeasurementError(".dockerignore changed during measurement")
        for service, definition in definitions.items():
            if digest((root / definition).read_bytes()) != definition_hashes[service]:
                raise MeasurementError("Dockerfile changed during measurement: " + definition.as_posix())
    except OSError as error:
        raise MeasurementError("Build inputs disappeared or became unreadable during measurement") from error


def measure_phase(mode, root, output, platform, bases, docker=None):
    validate_platform(platform)
    validate_bases(bases)
    docker = docker or Docker(root)
    with run_lock(output):
        path = output / ("images-" + mode + ".json")
        if path.exists():
            raise MeasurementError("Refusing to overwrite a measured or failed phase; use a new output directory")
        source = source_state(root)
        try:
            rules = digest((root / ".dockerignore").read_bytes())
        except OSError as error:
            raise MeasurementError("A root .dockerignore is required") from error
        baseline = None
        if mode == "distroless":
            baseline = read_json(output / "images-naive.json")
            validate_record(baseline, "naive")
            for field, value in [("platform", platform), ("baseImages", bases), ("dockerignoreSha256", rules)]:
                if baseline.get(field) != value:
                    raise MeasurementError("Final phase changed " + field)
            for field in ["gitSha", "fingerprint", "files"]:
                if baseline.get("source", {}).get(field) != source.get(field):
                    raise MeasurementError("Final phase changed source " + field)
        definitions = {service: Path("services") / service / ("Dockerfile.naive" if mode == "naive" else "Dockerfile") for service in SERVICES}
        if any(not (root / file).is_file() for file in definitions.values()):
            raise MeasurementError("All six " + mode + " Dockerfiles must exist before starting")
        definition_hashes = {service: digest((root / definition).read_bytes()) for service, definition in definitions.items()}
        run_path = output / "run.json"
        if run_path.exists():
            run = read_json(run_path)
        else:
            run = {"runId": datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:8], "createdAt": now()}
            write_json(run_path, run)
        record = {"mode": mode, "status": "building", "platform": platform, "source": source, "baseImages": bases, "dockerignoreSha256": rules, "dockerfileHashes": definition_hashes, "startedAt": now(), "sizeDefinition": SIZE_DEFINITION, "runId": run["runId"], "images": []}
        write_json(path, record)
        try:
            record["environment"] = environment(docker, output, mode)
            if baseline and baseline.get("environment", {}).get("engineFingerprint") != record["environment"]["engineFingerprint"]:
                raise MeasurementError("Final phase changed Docker daemon/version/storage semantics")
            for name in (["go"] if mode == "naive" else ["go", "runtime"]):
                pull = ["docker", "pull", "--platform", platform, bases[name]]
                docker.logged(pull, output / "logs" / (mode + "-pull-" + name + ".log"))
                base_path = Path("inspect") / (mode + "-base-" + name + ".json")
                base_image, inspection_method = inspect_image(docker, bases[name], platform, output / base_path)
                record.setdefault("baseInspections", {})[name] = {"reference": bases[name], "id": base_image["Id"], "os": base_image["Os"], "architecture": base_image["Architecture"], "platformInspection": inspection_method, "rawInspection": base_path.as_posix()}
                write_json(path, record)
            for service in SERVICES:
                assert_build_inputs(root, source, rules, definitions, definition_hashes)
                definition = definitions[service]
                prebuild_hash = definition_hashes[service]
                tag = "helmsman/" + service + ":" + mode + "-" + run["runId"]
                command = ["docker", "buildx", "build", "--platform", platform, "--load", "--progress", "plain", "--file", definition.as_posix(), "--tag", tag, "--build-arg", "GO_IMAGE=" + bases["go"]]
                if mode == "distroless":
                    command += ["--build-arg", "RUNTIME_IMAGE=" + bases["runtime"]]
                command += ["."]
                print("Building " + mode + " " + service, flush=True)
                log_path = Path("logs") / (mode + "-" + service + ".log")
                docker.logged(command, output / log_path)
                assert_build_inputs(root, source, rules, definitions, definition_hashes)
                inspect_path = Path("inspect") / (mode + "-" + service + ".json")
                image, inspection_method = inspect_image(docker, tag, platform, output / inspect_path)
                item = {"service": service, "tag": tag, "id": image["Id"], "sizeBytes": image["Size"], "os": image["Os"], "architecture": image["Architecture"], "configUser": (image.get("Config") or {}).get("User", ""), "inspectedAt": now(), "platformInspection": inspection_method, "dockerfile": definition.as_posix(), "dockerfileSha256": prebuild_hash, "dockerfileSha256BeforeBuild": prebuild_hash, "dockerfileSha256AfterBuild": digest((root / definition).read_bytes()), "buildCommand": command, "buildLog": log_path.as_posix(), "rawInspection": inspect_path.as_posix()}
                list_path = Path("image-list") / (mode + "-" + service + ".json")
                item.update(image_list_sizes(docker, tag, image["Id"], platform, output / list_path))
                if item["dockerImagesBytes"] is not None:
                    item["rawImageList"] = list_path.as_posix()
                assert_build_inputs(root, source, rules, definitions, definition_hashes)
                record["images"].append(item)
                write_json(path, record)
                print(service + ": " + str(item["sizeBytes"]) + " Docker-reported bytes", flush=True)
            assert_build_inputs(root, source, rules, definitions, definition_hashes)
            record["completedAt"] = now()
            record["status"] = "complete"
            validate_record(record, mode)
            write_json(path, record)
        except Exception as error:
            record["status"] = "failed"
            record.pop("completedAt", None)
            record["failedAt"] = now()
            record["error"] = str(error)
            write_json(path, record)
            raise
        return record


def compare_run(output, expected_platform=None):
    with run_lock(output):
        naive = read_json(output / "images-naive.json")
        final = read_json(output / "images-distroless.json")
        validate_pair(naive, final)
        if expected_platform is not None and naive["platform"] != expected_platform:
            raise MeasurementError("Requested platform differs from comparison platform")
        left = {item["service"]: item for item in naive["images"]}
        right = {item["service"]: item for item in final["images"]}
        rows = []
        for service in SERVICES:
            before, after = left[service]["sizeBytes"], right[service]["sizeBytes"]
            percent = Decimal(before - after) / Decimal(before) * 100
            rows.append({"service": service, "naiveBytes": before, "distrolessBytes": after, "savedBytes": before - after, "reductionPercent": float(percent), "naiveImageId": left[service]["id"], "distrolessImageId": right[service]["id"]})
            for metric, prefix in [("dockerImagesBytes", "dockerImages"), ("unpackedBytes", "unpacked")]:
                first, second = left[service].get(metric), right[service].get(metric)
                available = type(first) is int and first > 0 and type(second) is int and second > 0
                rows[-1].update({prefix + "NaiveBytes": first, prefix + "DistrolessBytes": second, prefix + "ReductionPercent": float(Decimal(first - second) / Decimal(first) * 100) if available else None})
        report = {"platform": naive["platform"], "source": naive["source"], "baseImages": naive["baseImages"], "engineFingerprint": naive["environment"]["engineFingerprint"], "sizeDefinition": SIZE_DEFINITION, "formula": "(naiveBytes - distrolessBytes) / naiveBytes * 100", "images": rows}
        write_json(output / "image-sizes.json", report)
        with (output / "image-sizes.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        table = ["# Measured image sizes", "", "Platform: `" + report["platform"] + "`. " + SIZE_DEFINITION + ".", "", "| Service | Naive bytes | Distroless bytes | Reduction |", "| --- | ---: | ---: | ---: |"]
        table += ["| {service} | {naiveBytes} | {distrolessBytes} | {reductionPercent:.6f}% |".format(**row) for row in rows]
        for prefix, title in [("dockerImages", "Filtered Docker image-list API Size"), ("unpacked", "Available platform image Unpacked bytes")]:
            table += ["", "## " + title, ""]
            if all(row[prefix + "ReductionPercent"] is not None for row in rows):
                table += ["| Service | Naive bytes | Distroless bytes | Reduction |", "| --- | ---: | ---: | ---: |"]
                table += ["| {} | {} | {} | {:.6f}% |".format(row["service"], row[prefix + "NaiveBytes"], row[prefix + "DistrolessBytes"], row[prefix + "ReductionPercent"]) for row in rows]
            else:
                table += ["Not available for every matched pair on this Docker endpoint/store; no values were inferred."]
        (output / "image-sizes.md").write_text("\n".join(table) + "\n")
        print("\n".join(table), flush=True)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("naive", "distroless", "compare", "all"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--platform", required=True, choices=("linux/arm64", "linux/amd64"))
    parser.add_argument("--bases", type=Path, default=ROOT / "containers" / "base-images.json")
    args = parser.parse_args()
    try:
        if args.phase == "compare":
            compare_run(args.output.resolve(), expected_platform=args.platform)
            return
        bases = read_json(args.bases)
        phases = ("naive", "distroless") if args.phase == "all" else (args.phase,)
        for mode in phases:
            measure_phase(mode, ROOT, args.output.resolve(), args.platform, bases)
        if args.phase == "all":
            compare_run(args.output.resolve(), expected_platform=args.platform)
    except (MeasurementError, OSError, ValueError) as error:
        parser.exit(1, "Measurement failed: " + str(error) + "\n")


if __name__ == "__main__":
    main()
