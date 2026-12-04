"""Measurement state guards use synthetic images; no Docker calls are made."""
import hashlib
import importlib.util
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest
import sys
from unittest.mock import patch


MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "measure-images.py"
SPEC = importlib.util.spec_from_file_location("helmsman_measure_images", MODULE_PATH)
measure = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(measure)


BASES = {"go": "golang:fixture@sha256:" + "a" * 64, "runtime": "distroless:fixture@sha256:" + "b" * 64}


class FakeDocker:
    def __init__(self, wrong_arch=False, fail_service=None):
        self.commands = []
        self.wrong_arch = wrong_arch
        self.fail_service = fail_service
        self.daemon_id = "fixture-daemon"
        self.after_build = None

    def capture(self, args):
        self.commands.append(list(args))
        if args[1] == "version":
            return json.dumps({"Client": {"Version": "fixture"}, "Server": {"Version": "fixture"}})
        if args[1] == "info":
            return json.dumps({"serverOs": "linux", "serverArchitecture": "aarch64", "cpus": 2, "memoryBytes": 1024, "storageDriver": "fixture-storage", "driverStatus": [], "daemonId": self.daemon_id})
        reference = args[-1]
        size = 1000 if ":naive-" in reference else 100
        architecture = "amd64" if self.wrong_arch and "gateway" in reference else "arm64"
        return json.dumps([{"Id": "sha256:" + hashlib.sha256(reference.encode()).hexdigest(), "Size": size, "Os": "linux", "Architecture": architecture, "Config": {"User": "65532:65532" if ":distroless-" in reference else ""}, "RepoDigests": [reference]}])

    def logged(self, args, path):
        self.commands.append(list(args))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Synthetic Docker command output for a unit test.\n")
        if self.fail_service and "buildx" in args and f"services/{self.fail_service}/Dockerfile.naive" in args:
            raise measure.MeasurementError("synthetic build failure")
        if self.after_build and "buildx" in args:
            self.after_build(args)

    def image_list(self, reference):
        size = 2000 if ":naive-" in reference else 200
        return [{"Id": "sha256:" + hashlib.sha256(reference.encode()).hexdigest(), "RepoTags": [reference], "Size": size, "Manifests": [{"Available": True, "ImageData": {"Platform": {"os": "linux", "architecture": "arm64"}, "Size": {"Unpacked": size - 10}}}]}]


class ImageMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.print_patch = patch("builtins.print")
        self.print_patch.start()
        self.addCleanup(self.print_patch.stop)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / "source with spaces"
        self.root.mkdir()
        (self.root / "go.mod").write_text("module fixture\ngo 1.27.4\n")
        (self.root / ".dockerignore").write_text(".git\n")
        for service in measure.SERVICES:
            folder = self.root / "services" / service
            folder.mkdir(parents=True)
            (folder / "main.go").write_text("package main\nfunc main() {}\n")
            (folder / "Dockerfile.naive").write_text("FROM fixture\n")
            (folder / "Dockerfile").write_text("FROM fixture AS builder\nFROM runtime\n")
        self.output = Path(self.directory.name) / "evidence with spaces"
        self.docker = FakeDocker()
        state = measure.production_source(self.root)
        state.update({"gitSha": "c" * 40, "dirty": True})
        self.source = state
        self.source_patch = patch.object(measure, "source_state", side_effect=lambda root: json.loads(json.dumps(self.source)))
        self.source_patch.start()
        self.addCleanup(self.source_patch.stop)

    def phase(self, mode, bases=None, platform="linux/arm64"):
        return measure.measure_phase(mode, self.root, self.output, platform, bases or BASES, self.docker)

    def test_distroless_cannot_start_before_complete_naive_baseline(self):
        with self.assertRaises(measure.MeasurementError):
            self.phase("distroless")
        self.assertEqual(self.docker.commands, [])

    def test_all_six_naive_records_exist_before_final_builds(self):
        self.phase("naive")
        baseline = json.loads((self.output / "images-naive.json").read_text())
        self.assertEqual(baseline["status"], "complete")
        self.assertEqual([image["service"] for image in baseline["images"]], list(measure.SERVICES))
        self.assertTrue(baseline["completedAt"])
        self.phase("distroless")
        builds = [command for command in self.docker.commands if "buildx" in command]
        self.assertEqual(len(builds), 12)
        self.assertTrue(all("Dockerfile.naive" in " ".join(command) for command in builds[:6]))
        self.assertTrue(all("Dockerfile.naive" not in " ".join(command) for command in builds[6:]))

    def test_completed_measurements_cannot_be_overwritten(self):
        self.phase("naive")
        before = (self.output / "images-naive.json").read_bytes()
        with self.assertRaises(measure.MeasurementError):
            self.phase("naive")
        self.assertEqual(before, (self.output / "images-naive.json").read_bytes())

    def test_wrong_architecture_fails_and_preserves_failure(self):
        self.docker.wrong_arch = True
        with self.assertRaises(measure.MeasurementError):
            self.phase("naive")
        record = json.loads((self.output / "images-naive.json").read_text())
        self.assertEqual(record["status"], "failed")
        self.assertNotIn("completedAt", record)
        with self.assertRaises(measure.MeasurementError):
            self.phase("distroless")

    def test_partial_failure_is_preserved_and_blocks_final_phase(self):
        self.docker.fail_service = "orders"
        with self.assertRaises(measure.MeasurementError):
            self.phase("naive")
        record = json.loads((self.output / "images-naive.json").read_text())
        self.assertEqual(record["status"], "failed")
        self.assertEqual(len(record["images"]), 3)
        with self.assertRaises(measure.MeasurementError):
            self.phase("distroless")

    def test_changed_source_revision_rules_or_bases_block_final_phase(self):
        self.phase("naive")
        for field in ["fingerprint", "gitSha"]:
            original = self.source[field]
            self.source[field] = "different"
            with self.assertRaises(measure.MeasurementError):
                self.phase("distroless")
            self.source[field] = original
        (self.root / ".dockerignore").write_text("different rules\n")
        with self.assertRaises(measure.MeasurementError):
            self.phase("distroless")
        (self.root / ".dockerignore").write_text(".git\n")
        with self.assertRaises(measure.MeasurementError):
            self.phase("distroless", bases={**BASES, "runtime": "other@sha256:" + "d" * 64})

    def test_comparison_reports_exact_bytes_and_real_formula(self):
        self.phase("naive")
        self.phase("distroless")
        comparison = measure.compare_run(self.output)
        self.assertEqual(len(comparison["images"]), 6)
        self.assertTrue(all(image["naiveBytes"] == 1000 and image["distrolessBytes"] == 100 and image["reductionPercent"] == 90.0 for image in comparison["images"]))
        self.assertTrue(all(image["dockerImagesNaiveBytes"] == 2000 and image["dockerImagesDistrolessBytes"] == 200 and image["dockerImagesReductionPercent"] == 90.0 for image in comparison["images"]))
        self.assertTrue((self.output / "image-sizes.csv").exists())
        self.assertIn("90.000000%", (self.output / "image-sizes.md").read_text())

    def test_missing_duplicate_or_nonpositive_sizes_cannot_be_compared(self):
        self.phase("naive")
        self.phase("distroless")
        path = self.output / "images-distroless.json"
        original = json.loads(path.read_text())
        for size in [0, -1, True]:
            changed = json.loads(json.dumps(original))
            changed["images"][0]["sizeBytes"] = size
            path.write_text(json.dumps(changed))
            with self.assertRaises(measure.MeasurementError):
                measure.compare_run(self.output)
        for images in [original["images"][:-1], original["images"][:-1] + [original["images"][0]]]:
            changed = {**original, "images": images}
            path.write_text(json.dumps(changed))
            with self.assertRaises(measure.MeasurementError):
                measure.compare_run(self.output)

    def test_production_fingerprint_includes_go_sum_but_not_tests_or_dockerfiles(self):
        before = measure.production_source(self.root)["fingerprint"]
        (self.root / "services/gateway/main_test.go").write_text("package main\n")
        (self.root / "services/gateway/Dockerfile").write_text("new definition\n")
        self.assertEqual(measure.production_source(self.root)["fingerprint"], before)
        (self.root / "go.sum").write_text("dependency fixture\n")
        self.assertNotEqual(measure.production_source(self.root)["fingerprint"], before)

    def test_changed_docker_daemon_blocks_final_measurements(self):
        self.phase("naive")
        self.docker.daemon_id = "another-fixture-daemon"
        with self.assertRaises(measure.MeasurementError):
            self.phase("distroless")
        state = json.loads((self.output / "images-distroless.json").read_text())
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["images"], [])

    def test_compare_rejects_missing_identity_evidence(self):
        self.phase("naive")
        self.phase("distroless")
        for name in ["images-naive.json", "images-distroless.json"]:
            path = self.output / name
            state = json.loads(path.read_text())
            state.pop("source")
            state.pop("environment")
            path.write_text(json.dumps(state))
        with self.assertRaises(measure.MeasurementError):
            measure.compare_run(self.output)

    def test_wrong_requested_comparison_platform_writes_no_report(self):
        self.phase("naive")
        self.phase("distroless")
        argv = [str(MODULE_PATH), "compare", "--output", str(self.output), "--platform", "linux/amd64"]
        with patch.object(sys, "argv", argv), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as failure:
                measure.main()
        self.assertEqual(failure.exception.code, 1)
        self.assertFalse((self.output / "image-sizes.json").exists())

    def assert_last_build_mutation_fails(self, mutate):
        self.phase("naive")

        def after_build(args):
            if "services/notifications/Dockerfile" in args:
                mutate()

        self.docker.after_build = after_build
        with self.assertRaises(measure.MeasurementError):
            self.phase("distroless")
        state = json.loads((self.output / "images-distroless.json").read_text())
        self.assertEqual(state["status"], "failed")
        self.assertNotIn("completedAt", state)
        self.assertEqual(len(state["images"]), 5)
        self.assertTrue((self.output / "logs/distroless-notifications.log").exists())

    def test_last_build_dockerfile_mutation_is_rejected(self):
        path = self.root / "services/notifications/Dockerfile"
        self.assert_last_build_mutation_fails(lambda: path.write_text("changed while build ran\n"))

    def test_last_build_ignore_mutation_is_rejected(self):
        self.assert_last_build_mutation_fails(lambda: (self.root / ".dockerignore").write_text("changed while build ran\n"))

    def test_last_build_head_mutation_is_rejected(self):
        self.assert_last_build_mutation_fails(lambda: self.source.update(gitSha="d" * 40))

    def test_recorded_dockerfile_hash_identifies_prebuild_definition(self):
        before = hashlib.sha256((self.root / "services/notifications/Dockerfile.naive").read_bytes()).hexdigest()
        record = self.phase("naive")
        last = record["images"][-1]
        self.assertEqual(last["dockerfileSha256"], before)
        self.assertEqual(last["dockerfileSha256BeforeBuild"], before)
        self.assertEqual(last["dockerfileSha256AfterBuild"], before)

    def inspect_with_error(self, message, wrong_arch=False):
        docker = FakeDocker(wrong_arch=wrong_arch)
        original = docker.capture

        def capture(args):
            if "--platform" in args:
                docker.commands.append(list(args))
                raise measure.MeasurementError(message)
            return original(args)

        docker.capture = capture
        return docker

    def test_unsupported_inspect_platform_flag_uses_validated_fallback(self):
        docker = self.inspect_with_error("Command failed: docker image inspect; unknown flag: --platform\nUsage: docker image inspect")
        path = self.output / "inspect-fallback.json"
        image, method = measure.inspect_image(docker, "helmsman/gateway:fixture", "linux/arm64", path)
        self.assertEqual(image["Architecture"], "arm64")
        self.assertEqual(method, "validated-fallback")
        self.assertEqual(docker.commands[1], ["docker", "image", "inspect", "helmsman/gateway:fixture"])
        self.assertNotIn("platformInspection", json.loads(path.read_text())[0])

    def test_unsupported_platform_flag_never_accepts_wrong_architecture(self):
        docker = self.inspect_with_error("unknown flag: --platform", wrong_arch=True)
        with self.assertRaisesRegex(measure.MeasurementError, "does not match requested platform"):
            measure.inspect_image(docker, "helmsman/gateway:fixture", "linux/arm64", self.output / "wrong-platform.json")
        self.assertEqual(len(docker.commands), 2)

    def test_unrelated_inspection_errors_never_trigger_fallback(self):
        for message in ["", "permission denied", "daemon unavailable", "unknown flag: --platform-extra", "unrelated error mentioning unknown flag: --platform"]:
            docker = self.inspect_with_error(message)
            with self.assertRaises(measure.MeasurementError):
                measure.inspect_image(docker, "helmsman/gateway:fixture", "linux/arm64", self.output / "unrelated-error.json")
            self.assertEqual(len(docker.commands), 1)

    def test_image_and_base_records_name_explicit_platform_selection(self):
        record = self.phase("naive")
        self.assertTrue(all(image["platformInspection"] == "explicit-platform" for image in record["images"]))
        self.assertEqual(record["baseInspections"]["go"]["platformInspection"], "explicit-platform")


if __name__ == "__main__":
    unittest.main()
