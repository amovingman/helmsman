import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("container_checks", Path(__file__).resolve().parents[1] / "scripts/test-containers.py")
checks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checks)


class ContainerHarnessTests(unittest.TestCase):
    def measurements(self):
        return {
            "mode": "naive", "platform": "linux/arm64", "completedAt": "2026-11-24T00:00:00Z",
            "images": [{"service": name, "id": "sha256:" + str(index) * 64, "sizeBytes": 100,
                        "os": "linux", "architecture": "arm64", "configUser": ""}
                       for index, name in enumerate(checks.SERVICES, 1)],
        }

    def load(self, data):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "images-naive.json"
            path.write_text(json.dumps(data))
            return checks.load_measurements(path, "naive")

    def test_requires_exact_six_services_and_matching_architecture(self):
        self.assertEqual(set(self.load(self.measurements())), set(checks.SERVICES))
        for change in ["missing", "duplicate", "wrong architecture", "wrong platform"]:
            data = self.measurements()
            if change == "missing":
                data["images"].pop()
            elif change == "duplicate":
                data["images"][-1]["service"] = data["images"][0]["service"]
            elif change == "wrong architecture":
                data["images"][0]["architecture"] = "amd64"
            else:
                data["platform"] = "windows/arm64"
            with self.subTest(change=change), self.assertRaises(checks.CheckError):
                self.load(data)

    def test_dependencies_use_private_dns_without_rewriting_host_evidence(self):
        services = [type("Service", (), {"url": "http://127.0.0.1:41000", "name": "hm-inventory"})()]
        original = {"INVENTORY_URL": services[0].url, "DEMO_PASSWORD": services[0].url}
        rewritten = checks.rewrite_dependency_urls(original, services)
        self.assertEqual(rewritten["INVENTORY_URL"], "http://hm-inventory:8080")
        self.assertEqual(rewritten["DEMO_PASSWORD"], original["DEMO_PASSWORD"])
        self.assertEqual(original["INVENTORY_URL"], services[0].url)

    def test_command_failure_does_not_expose_runtime_credentials(self):
        failure = subprocess.CompletedProcess([], 1, stdout="", stderr="fixture-secret")
        with patch.object(checks.subprocess, "run", return_value=failure):
            with self.assertRaises(checks.CheckError) as caught:
                checks.Docker().run("create", "--env", "DEMO_PASSWORD=fixture-secret")
        self.assertNotIn("fixture-secret", str(caught.exception))

    def test_reused_host_port_resolves_to_the_latest_container(self):
        old = type("Service", (), {"url": "http://127.0.0.1:41000", "name": "old"})()
        new = type("Service", (), {"url": old.url, "name": "new"})()
        self.assertEqual(checks.rewrite_dependency_urls({"AUTH_URL": new.url}, [old, new])["AUTH_URL"], "http://new:8080")

    def test_containerd_child_manifest_uses_verified_immutable_index_reference(self):
        platform_id = "sha256:" + "1" * 64
        run_reference = "helmsman/gateway@sha256:" + "2" * 64
        image = {"service": "gateway", "id": platform_id, "os": "linux", "architecture": "arm64", "rawInspection": "gateway.json"}
        calls = []

        class FakeDocker:
            def run(self, *args, **kwargs):
                calls.append(args)
                return json.dumps({"Id": platform_id, "Os": "linux", "Architecture": "arm64"})

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "gateway.json").write_text(json.dumps([{"Id": platform_id, "Os": "linux", "Architecture": "arm64", "RepoDigests": [run_reference]}]))
            result = checks.resolve_run_references(FakeDocker(), {"gateway": image}, root, "linux/arm64")
        self.assertEqual(result["gateway"]["runReference"], run_reference)
        self.assertEqual(result["gateway"]["id"], platform_id)
        self.assertEqual(result["gateway"]["runInspectionMethod"], "platform-selected")
        self.assertEqual(calls, [("image", "inspect", "--platform", "linux/arm64", "--format", "{{json .}}", run_reference)])
        self.assertNotIn("runReference", image)

    def test_classic_store_falls_back_to_verified_config_image_id(self):
        platform_id = "sha256:" + "3" * 64
        image = {"service": "gateway", "id": platform_id, "os": "linux", "architecture": "amd64"}

        class FakeDocker:
            def run(self, *args, **kwargs):
                return json.dumps({"Id": platform_id, "Os": "linux", "Architecture": "amd64"})

        result = checks.resolve_run_references(FakeDocker(), {"gateway": image}, Path("unused"), "linux/amd64")
        self.assertEqual(result["gateway"]["runReference"], platform_id)

    def test_docker28_native_inspect_fallback_requires_verified_identity(self):
        image = {"service": "gateway", "id": "sha256:" + "3" * 64, "os": "linux", "architecture": "amd64"}
        calls = []

        class FakeDocker:
            def run(self, *args, **kwargs):
                calls.append(args)
                if "--platform" in args:
                    raise checks.CheckError("Docker image failed (exit 125): unknown flag: --platform\nSee help")
                return json.dumps({"Id": image["id"], "Os": "linux", "Architecture": "amd64"})

        result = checks.resolve_run_references(FakeDocker(), {"gateway": image}, Path("unused"), "linux/amd64")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], ("image", "inspect", "--format", "{{json .}}", image["id"]))
        self.assertEqual(result["gateway"]["runReference"], image["id"])
        self.assertEqual(result["gateway"]["runInspectionMethod"], "native-verified")

    def test_native_inspect_fallback_rejects_wrong_id_architecture_and_os(self):
        image = {"service": "gateway", "id": "sha256:" + "3" * 64, "os": "linux", "architecture": "amd64"}
        for field, wrong in [("Id", "sha256:" + "4" * 64), ("Architecture", "arm64"), ("Os", "windows")]:
            calls = []

            class FakeDocker:
                def run(self, *args, **kwargs):
                    calls.append(args)
                    if "--platform" in args:
                        raise checks.CheckError("Docker image failed (exit 125): unknown flag: --platform\n")
                    result = {"Id": image["id"], "Os": "linux", "Architecture": "amd64"}
                    result[field] = wrong
                    return json.dumps(result)

            with self.subTest(field=field), self.assertRaises(checks.CheckError):
                checks.resolve_run_references(FakeDocker(), {"gateway": image}, Path("unused"), "linux/amd64")
            self.assertEqual(len(calls), 2)

    def test_native_inspect_fallback_does_not_retry_unrelated_errors(self):
        image = {"service": "gateway", "id": "sha256:" + "3" * 64, "os": "linux", "architecture": "amd64"}
        for diagnostic in ["daemon unavailable", "unknown flag: --platform-extra\n", "unknown flag: --format\n", "API version unsupported"]:
            calls = []

            class FakeDocker:
                def run(self, *args, **kwargs):
                    calls.append(args)
                    raise checks.CheckError(diagnostic)

            with self.subTest(diagnostic=diagnostic), self.assertRaises(checks.CheckError):
                checks.resolve_run_references(FakeDocker(), {"gateway": image}, Path("unused"), "linux/amd64")
            self.assertEqual(len(calls), 1)

    def test_immutable_index_must_resolve_to_the_measured_platform_identity(self):
        image = {"service": "gateway", "id": "sha256:" + "1" * 64, "os": "linux", "architecture": "arm64"}

        class FakeDocker:
            def run(self, *args, **kwargs):
                return json.dumps({"Id": "sha256:" + "9" * 64, "Os": "linux", "Architecture": "arm64"})

        with self.assertRaises(checks.CheckError):
            checks.resolve_run_references(FakeDocker(), {"gateway": image}, Path("unused"), "linux/arm64")

    def test_failure_logs_are_redacted_without_mutating_business_assertion_input(self):
        original = [{"event": "http_request", "message": "fixture-secret", "token": "v1.payload.signature"}]
        safe, redacted = checks.redacted_events(original, ["fixture-secret"])
        self.assertTrue(redacted)
        self.assertEqual(original[0]["message"], "fixture-secret")
        self.assertNotIn("fixture-secret", json.dumps(safe))
        self.assertNotIn("v1.payload.signature", json.dumps(safe))

    def test_persist_redacts_auth_secrets_leaked_by_another_service(self):
        class FakeService:
            def __init__(self, name, private_values, events):
                self.name, self.private_values, self.events = name, private_values, events
                self.container_id, self.url = name + "-id", "http://127.0.0.1:40000"
                self.process = type("Process", (), {"pid": 100})()

            def snapshot(self):
                return self.events

            def state(self):
                return {"Running": False, "ExitCode": 0, "OOMKilled": False}

        auth = FakeService("auth", ["auth-owned-secret"], [{"event": "http_request"}])
        gateway = FakeService("gateway", [], [{"event": "http_request", "unexpectedField": "auth-owned-secret"}])
        harness = checks.Harness.__new__(checks.Harness)
        harness.services, harness.lifecycle_results = [auth, gateway], []
        harness.images = {name: {"id": "sha256:" + "1" * 64, "runReference": "sha256:" + "1" * 64, "runPlatform": "linux/arm64"} for name in ["auth", "gateway"]}
        with tempfile.TemporaryDirectory() as folder:
            harness.output = Path(folder)
            with self.assertRaises(checks.CheckError):
                harness.persist()
            saved = (harness.output / "containers/1-gateway.jsonl").read_text()
        self.assertNotIn("auth-owned-secret", saved)
        self.assertIn("[REDACTED]", saved)
        self.assertEqual(gateway.events[0]["unexpectedField"], "auth-owned-secret")

    def test_static_elf_rejects_dynamic_interpreter(self):
        header = bytearray(120)
        header[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<Q", header, 32, 64)
        struct.pack_into("<HH", header, 54, 56, 1)
        self.assertTrue(checks.is_static_elf(bytes(header)))
        struct.pack_into("<I", header, 64, 3)
        self.assertFalse(checks.is_static_elf(bytes(header)))
        self.assertFalse(checks.is_static_elf(b"not an ELF"))

    def test_cleanup_attempts_every_owned_resource_after_one_failure(self):
        calls = []

        class FakeDocker:
            def run(self, *args, **kwargs):
                calls.append(args)
                if args == ("rm", "-f", "first"):
                    raise checks.CheckError("failed removal")

        failures = checks.cleanup_owned(FakeDocker(), ["first", "second"], "owned-network")
        self.assertEqual(len(failures), 1)
        self.assertEqual(calls, [("rm", "-f", "first"), ("rm", "-f", "second"), ("network", "rm", "owned-network")])

    def test_ambiguous_create_recovers_only_exact_names_with_this_run_label(self):
        calls = []
        owned_id, unrelated_id = "a" * 64, "b" * 64

        class FakeDocker:
            def run(self, *args, **kwargs):
                calls.append(args)
                if args[:2] == ("container", "ls"):
                    return owned_id + " pending-owned\n" + unrelated_id + " unrelated-name\n"
                if args[:2] == ("network", "ls"):
                    return "owned-network\nunrelated-network\n"
                return ""

        failures = checks.cleanup_owned(FakeDocker(), [], "owned-network", run_id="run-owner", pending_names=["pending-owned"])
        self.assertEqual(failures, [])
        self.assertIn(("rm", "-f", owned_id), calls)
        self.assertNotIn(("rm", "-f", unrelated_id), calls)
        self.assertIn(("network", "rm", "owned-network"), calls)
        self.assertNotIn(("network", "rm", "unrelated-network"), calls)
        self.assertTrue(any("label=io.helmsman.container-check=run-owner" in call for call in calls))

    def test_network_constructor_cleans_its_network_after_ambiguous_creation(self):
        networks = {"unrelated-network": "unrelated-owner"}

        class FakeDocker:
            def run(self, *args, **kwargs):
                if args[:2] == ("network", "create"):
                    networks[args[-1]] = args[3]
                    raise checks.CheckError("create response timed out")
                if args[:2] == ("network", "ls"):
                    owner = args[3].removeprefix("label=")
                    return "\n".join(name for name, label in networks.items() if label == owner)
                if args[:2] == ("network", "rm"):
                    del networks[args[-1]]
                    return ""
                raise AssertionError("Unexpected fake operation")

        with self.assertRaises(checks.CheckError):
            checks.Harness({}, "naive", Path("unused"), docker=FakeDocker())
        self.assertEqual(networks, {"unrelated-network": "unrelated-owner"})

    def test_naive_runtime_rejects_an_unexpected_build_context_file(self):
        class FakeDocker:
            def run(self, *args, **kwargs):
                if args[0] == "inspect":
                    return ""
                if args[0] == "exec":
                    return "/src/go.mod\n/src/services/gateway/main.go\n/src/services/gateway/Dockerfile.naive\n"
                raise AssertionError("Unexpected fake operation")

        harness = checks.Harness.__new__(checks.Harness)
        harness.mode, harness.docker = "naive", FakeDocker()
        harness.images = {"gateway": {"expectedSourceFiles": ["go.mod", "services/gateway/main.go"]}}
        service = type("Service", (), {"name": "gateway", "container_id": "owned-id"})()
        with tempfile.TemporaryDirectory() as folder:
            harness.output = Path(folder)
            with self.assertRaises(checks.CheckError):
                harness.inspect_runtime(service)


if __name__ == "__main__":
    unittest.main()
