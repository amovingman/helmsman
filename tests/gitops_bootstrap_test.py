"""Activation refuses stale ownership/source/image state before applying projects.

All Docker, kind and Kubernetes boundaries are mocked; no live resources change.
"""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import nullcontext
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("gitops_bootstrap_guards", Path(__file__).resolve().parents[1] / "scripts/bootstrap-argocd.py")
bootstrap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bootstrap)


class ActivationGuardsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state = Path(self.directory.name)
        self.logs = self.state / "logs"
        self.logs.mkdir()
        self.owner = {"runId": "owner-run", "engineId": "engine-id", "nodeId": "a" * 64}
        self.inputs = {"fingerprint": "b" * 64, "files": {}, "revision": "c" * 40}
        self.architecture = "arm64"
        self.tag = "gitops-arm64-" + self.inputs["fingerprint"][:12]
        self.images = {"ownerRunId": self.owner["runId"], "engineId": self.owner["engineId"], "nodeId": self.owner["nodeId"],
                       "sourceFingerprint": self.inputs["fingerprint"], "imageArchitecture": "arm64", "images": [
                           {"service": name, "reference": "helmsman/" + name + ":" + self.tag,
                            "id": "sha256:" + str(index + 1) * 64, "architecture": "arm64"}
                           for index, name in enumerate(bootstrap.LOCAL.SERVICES)]}
        self.actual_ids = {image["reference"]: image["id"] for image in self.images["images"]}
        for image in self.images["images"]:
            image["configDigest"] = image["id"]
        self.config_ids = dict(self.actual_ids)
        self.containerd = False
        self.loaded_ids = dict(self.actual_ids)
        self.desired_fingerprint = self.inputs["fingerprint"]
        self.commands = []
        for target, name, value in [(bootstrap, "STATE", self.state),
                                    (bootstrap.LOCAL, "owned_cluster", lambda: self.owner),
                                    (bootstrap, "require_application_namespace", lambda owner: None),
                                    (bootstrap.LOCAL, "build_inputs", lambda: self.inputs),
                                    (bootstrap, "yaml_documents", self.documents),
                                    (bootstrap.LOCAL, "run", self.command)]:
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.kube = patch.object(bootstrap.LOCAL, "kube").start()
        self.addCleanup(patch.stopall)
        self.assert_inputs = patch.object(bootstrap.LOCAL, "assert_build_inputs").start()

    def documents(self, path):
        if path.name == "values.yaml":
            return [{"sourceFingerprint": self.desired_fingerprint}]
        if path.name == "projects.yaml":
            return [{"metadata": {"name": name}, "spec": {"sourceRepos": []}} for name in ("helmsman-root", "helmsman-services")]
        if path.name == "root.yaml":
            return [{"metadata": {"name": "helmsman-root"}, "spec": {"source": {"path": "deploy/argocd/apps"}}}]
        raise AssertionError("Unexpected YAML read: " + str(path))

    def command(self, command, **kwargs):
        self.commands.append(command)
        if command == ["docker", "info", "--format", "{{.Architecture}}"]:
            return self.architecture
        if command[:3] == ["docker", "image", "inspect"]:
            inspection = {"Id": self.actual_ids[command[-1]], "Os": "linux", "Architecture": self.architecture,
                          "Config": {"Labels": {"io.helmsman.gitops.inputs": self.inputs["fingerprint"]}}}
            if self.containerd:
                inspection["Descriptor"] = {"annotations": {"config.digest": self.config_ids[command[-1]]}}
            return json.dumps([inspection])
        if command[:4] == ["docker", "exec", "helmsman-control-plane", "crictl"]:
            return json.dumps({"status": {"id": self.loaded_ids[command[-1]]}})
        raise AssertionError("Unexpected external command: " + repr(command))

    def activate(self, image_mode="local", image_pull_secret=""):
        if image_mode == "local":
            (self.state / "images.json").write_text(json.dumps(self.images))
        bootstrap.activate("http://helmsman-git.helmsman-git.svc.cluster.local/helmsman.git", "main", "arm64", self.logs,
                           image_mode=image_mode, image_pull_secret=image_pull_secret)

    def assert_activation_stops(self, message):
        with self.assertRaisesRegex(RuntimeError, message):
            self.activate()
        self.kube.assert_not_called()
        self.assertFalse((self.state / "active.json").exists())

    def test_stale_cluster_identity_stops_before_any_apply_or_image_query(self):
        for key in ("ownerRunId", "engineId", "nodeId"):
            with self.subTest(key=key):
                original = self.images[key]
                self.images[key] = "different-identity"
                self.assert_activation_stops("different cluster")
                self.assertEqual(self.commands, [])
                self.images[key] = original

    def test_changed_application_source_stops_before_any_apply_or_image_query(self):
        self.inputs = dict(self.inputs, fingerprint="d" * 64)
        self.assert_activation_stops("source changed")
        self.assertEqual(self.commands, [])

    def test_old_committed_baseline_does_not_block_verified_current_activation(self):
        self.desired_fingerprint = "d" * 64
        self.activate()
        root = json.loads(self.kube.call_args_list[-1].kwargs["data"])
        parameters = {entry["name"]: entry["value"] for entry in root["spec"]["source"]["helm"]["parameters"]}
        self.assertEqual(parameters["sourceFingerprint"], self.inputs["fingerprint"])
        self.assertNotIn("imageMode", parameters)

    def test_image_preparation_uses_current_source_without_requiring_a_baseline_edit(self):
        self.desired_fingerprint = "d" * 64
        command = self.command
        with patch.object(bootstrap.LOCAL, "run", side_effect=lambda args, **kwargs: "" if args[:3] == ["kind", "load", "docker-image"] else command(args, **kwargs)):
            prepared = bootstrap.prepare_images(self.logs)
        self.assertEqual(prepared["sourceFingerprint"], self.inputs["fingerprint"])
        self.assertEqual(prepared["tag"], self.tag)
        self.assertEqual(len(prepared["images"]), 6)

    def test_published_activation_selects_explicit_mode_and_verified_architecture(self):
        self.activate("published", "helmsman-ghcr-pull")
        root = json.loads(self.kube.call_args_list[-1].kwargs["data"])
        parameters = {entry["name"]: entry["value"] for entry in root["spec"]["source"]["helm"]["parameters"]}
        self.assertEqual(parameters["imageMode"], "published")
        self.assertEqual(parameters["imageArchitecture"], "arm64")
        self.assertEqual(parameters["imagePullSecret"], "helmsman-ghcr-pull")
        active = json.loads((self.state / "active.json").read_text())
        self.assertEqual(active["imageMode"], "published")
        self.assertEqual(active["sourceFingerprint"], self.inputs["fingerprint"])
        self.assertEqual(active["imagePullSecret"], "helmsman-ghcr-pull")
        self.assertFalse((self.state / "images.json").exists())
        self.assertEqual(self.commands, [["docker", "info", "--format", "{{.Architecture}}"]])
        self.assert_inputs.assert_called_once_with(self.inputs)

    def test_published_activation_rejects_unknown_or_mismatched_architecture(self):
        for architecture, native, expected in (("386", "arm64", "Unsupported activation architecture"),
                                               ("amd64", "arm64", "differs from native engine"),
                                               ("amd64", "386", "Unsupported local image architecture")):
            with self.subTest(architecture=architecture, native=native):
                self.architecture = native
                with self.assertRaisesRegex(RuntimeError, expected):
                    bootstrap.activate(bootstrap.GITHUB_REPO, "main", architecture, self.logs, image_mode="published")
        self.kube.assert_not_called()
        self.assertFalse((self.state / "active.json").exists())

    def test_published_activation_refuses_source_edit_before_any_apply(self):
        self.assert_inputs.side_effect = RuntimeError("changed before activation")
        with self.assertRaisesRegex(RuntimeError, "changed before activation"):
            self.activate("published")
        self.kube.assert_not_called()

    def test_invalid_secret_name_or_local_secret_stops_before_any_cluster_operation(self):
        for mode, secret in (("published", "https://user:password@example.com"), ("published", ".bad"), ("published", "x..y"),
                             ("published", "x" * 254), ("local", "helmsman-ghcr-pull")):
            with self.subTest(mode=mode, secret=secret), self.assertRaisesRegex(RuntimeError, "Secret"):
                self.activate(mode, secret)
        self.kube.assert_not_called()
        self.assertEqual(self.commands, [])

    def test_unknown_image_mode_stops_before_cluster_checks(self):
        with self.assertRaisesRegex(RuntimeError, "Unsupported image mode"):
            self.activate("moving-tag")
        self.kube.assert_not_called()
        self.assertEqual(self.commands, [])

    def test_cli_forwards_selected_image_mode_with_prepared_native_architecture(self):
        (self.state / "images.json").write_text(json.dumps(self.images))
        for mode in ("local", "published"):
            with self.subTest(mode=mode):
                output = self.state / ("cli-" + mode)
                args = ["bootstrap-argocd.py", "activate", "--image-mode", mode, "--output", str(output)]
                secret = "helmsman-ghcr-pull" if mode == "published" else ""
                if secret:
                    args += ["--image-pull-secret", secret]
                    (self.state / "images.json").unlink()
                with patch("sys.argv", args), patch.object(bootstrap.LOCAL, "operation_lock", return_value=nullcontext()), patch.object(bootstrap, "activate") as activate:
                    bootstrap.main()
                activate.assert_called_once_with(bootstrap.GITHUB_REPO, "main", "arm64", output.resolve(), image_mode=mode, image_pull_secret=secret)

    def test_published_cli_rejects_unknown_native_architecture_without_images_state(self):
        self.architecture = "386"
        args = ["bootstrap-argocd.py", "activate", "--image-mode", "published", "--output", str(self.state / "cli-invalid")]
        with patch("sys.argv", args), patch.object(bootstrap.LOCAL, "operation_lock", return_value=nullcontext()), patch.object(bootstrap, "activate") as activate:
            with self.assertRaisesRegex(RuntimeError, "Unsupported local image architecture"):
                bootstrap.main()
        activate.assert_not_called()
        self.kube.assert_not_called()

    def test_native_architecture_mismatch_stops_before_apply(self):
        self.architecture = "amd64"
        self.assert_activation_stops("architecture differs")
        self.assertEqual(len(self.commands), 1)

    def test_host_image_retag_stops_before_apply(self):
        self.actual_ids[self.images["images"][0]["reference"]] = "sha256:" + "f" * 64
        self.assert_activation_stops("Docker image identity changed")

    def test_node_image_replacement_stops_before_apply(self):
        self.loaded_ids[self.images["images"][0]["reference"]] = "sha256:" + "e" * 64
        self.assert_activation_stops("Kind node image identity differs")

    def test_source_edit_during_image_checks_stops_before_apply(self):
        self.assert_inputs.side_effect = RuntimeError("changed during image checks")
        self.assert_activation_stops("changed during image checks")

    def test_containerd_manifest_and_configuration_have_distinct_verified_ids(self):
        self.containerd = True
        for index, image in enumerate(self.images["images"]):
            configuration = "sha256:" + format(index + 7, "x") * 64
            image["configDigest"] = configuration
            self.config_ids[image["reference"]] = configuration
            self.loaded_ids[image["reference"]] = configuration
            self.assertNotEqual(image["id"], configuration)
        self.activate()
        self.assertEqual(self.kube.call_count, 3)

    def test_invalid_configuration_digest_is_rejected(self):
        for value in ("sha256:short", "sha256:" + "g" * 64, "unexpected"):
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "Invalid image configuration digest"):
                bootstrap.config_digest({"Id": "sha256:" + "a" * 64, "Descriptor": {"annotations": {"config.digest": value}}})

    def test_classic_docker_configuration_ids_allow_project_and_root_activation(self):
        self.activate()
        self.assert_inputs.assert_called_once_with(self.inputs)
        self.assertEqual(self.kube.call_count, 3)
        self.assertTrue(all(call.args[:3] == ("apply", "-f", "-") for call in self.kube.call_args_list))
        active = json.loads((self.state / "active.json").read_text())
        self.assertEqual(active["ownerRunId"], self.owner["runId"])
        self.assertEqual(active["nodeId"], self.owner["nodeId"])


class InstallDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name) / "install"
        self.output.mkdir()
        self.owner = {"runId": "owner-run", "engineId": "engine-id", "nodeId": "a" * 64}
        self.commands = []

    def kube(self, *args, **kwargs):
        self.commands.append((args, kwargs))
        if args[:3] == ("get", "namespace", "argocd"):
            return self.owner["runId"]
        if args[:2] == ("get", "pods"):
            return "POD argocd-redis-1 Pending\nINIT redis-secret-init restartCount=2 reason=ImagePullBackOff\n"
        if args[:2] == ("get", "events"):
            return "Warning FailedPull redis-secret-init x " + "safe detail " * 10000
        if args[:2] == ("get", "crd"):
            return "CRD name=" + args[2] + "\nCONDITION type=Established status=True\n"
        raise AssertionError("Unexpected diagnostic command: " + repr(args))

    def fail_install(self, logs, progress):
        progress.update(stage="deployment/argocd-redis", owner=self.owner)
        raise RuntimeError("original startup timeout")

    def test_failure_preserves_original_error_and_projects_owned_diagnostics(self):
        with patch.object(bootstrap, "_install", self.fail_install), patch.object(bootstrap.LOCAL, "owned_cluster", return_value=self.owner), patch.object(bootstrap.LOCAL, "kube", side_effect=self.kube):
            with self.assertRaisesRegex(RuntimeError, "^original startup timeout$"):
                bootstrap.install(self.output)
        result = json.loads((self.output / "result.json").read_text())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failedStage"], "deployment/argocd-redis")
        self.assertEqual(result["diagnostics"]["status"], "captured")
        self.assertIn("ImagePullBackOff", (self.output / "diagnostics/pods.txt").read_text())
        self.assertLessEqual(len((self.output / "diagnostics/events.txt").read_text()), 32768)
        for args, kwargs in self.commands:
            command = " ".join(args)
            self.assertNotIn("secret", command.lower())
            self.assertNotIn("configmap", command.lower())
            self.assertNotIn(".env", command)
            self.assertNotEqual(args[args.index("-o") + 1], "json")
            self.assertEqual(args[0], "get")
            self.assertLessEqual(kwargs["timeout"], 20)

    def test_foreign_namespace_stops_before_reading_pods_events_or_crds(self):
        def foreign(*args, **kwargs):
            self.commands.append(args)
            return "foreign-owner"
        with patch.object(bootstrap.LOCAL, "owned_cluster", return_value=self.owner), patch.object(bootstrap.LOCAL, "kube", side_effect=foreign):
            result = bootstrap.capture_install_diagnostics(self.output, self.owner)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(self.commands[0][:3], ("get", "namespace", "argocd"))

    def test_changed_node_stops_before_any_kubernetes_diagnostic_query(self):
        with patch.object(bootstrap.LOCAL, "owned_cluster", return_value=dict(self.owner, nodeId="b" * 64)), patch.object(bootstrap.LOCAL, "kube") as kube:
            result = bootstrap.capture_install_diagnostics(self.output, self.owner)
        self.assertEqual(result["status"], "skipped")
        kube.assert_not_called()

    def test_diagnostic_query_failure_never_replaces_original_install_error(self):
        with patch.object(bootstrap, "_install", self.fail_install), patch.object(bootstrap.LOCAL, "owned_cluster", return_value=self.owner), patch.object(bootstrap.LOCAL, "kube", side_effect=RuntimeError("diagnostic API unavailable")):
            with self.assertRaisesRegex(RuntimeError, "^original startup timeout$"):
                bootstrap.install(self.output)
        result = json.loads((self.output / "result.json").read_text())
        self.assertEqual(result["error"], "original startup timeout")
        self.assertEqual(result["diagnostics"]["status"], "skipped")

    def test_real_install_path_names_failed_redis_rollout_without_extending_timeout(self):
        (self.output / "owner.json").write_text(json.dumps(self.owner))
        rollout_calls = []
        def startup(*args, **kwargs):
            if args[:3] == ("rollout", "status", "deployment/argocd-redis"):
                rollout_calls.append((args, kwargs))
                raise RuntimeError("original startup timeout")
            if args[:2] == ("get", "clusterrolebinding") or args[0] in ("apply", "wait"):
                return ""
            return self.kube(*args, **kwargs)
        with patch.object(bootstrap.LOCAL, "STATE", self.output), patch.object(bootstrap.LOCAL, "owned_cluster", return_value=self.owner), patch.object(bootstrap, "require_application_namespace"), patch.object(bootstrap, "ensure_namespace"), patch.object(bootstrap.LOCAL, "kube", side_effect=startup):
            with self.assertRaisesRegex(RuntimeError, "^original startup timeout$"):
                bootstrap.install(self.output)
        result = json.loads((self.output / "result.json").read_text())
        self.assertEqual(result["failedStage"], "deployment/argocd-redis")
        self.assertIn("--timeout=240s", rollout_calls[0][0])
        self.assertEqual(rollout_calls[0][1]["timeout"], 260)
        self.assertEqual(result["diagnostics"]["status"], "captured")

    def test_diagnostics_redact_known_credentials_and_authenticated_urls(self):
        def projected(*args, **kwargs):
            value = self.kube(*args, **kwargs)
            if args[:2] == ("get", "pods"):
                value += "private-fixture-password https://user:password@example.com/repo"
            return value
        with patch.dict("os.environ", {"DEMO_PASSWORD": "private-fixture-password"}), patch.object(bootstrap.LOCAL, "owned_cluster", return_value=self.owner), patch.object(bootstrap.LOCAL, "kube", side_effect=projected):
            result = bootstrap.capture_install_diagnostics(self.output, self.owner)
        self.assertEqual(result["status"], "captured")
        text = (self.output / "diagnostics/pods.txt").read_text()
        self.assertNotIn("private-fixture-password", text)
        self.assertNotIn("user:password", text)
        self.assertIn("[REDACTED]", text)

    def test_output_directory_must_be_fresh_before_any_cluster_operation(self):
        with patch("sys.argv", ["bootstrap-argocd.py", "install", "--output", str(self.output)]), patch.object(bootstrap, "STATE", self.output), patch.object(bootstrap.LOCAL, "operation_lock") as lock:
            with self.assertRaises(SystemExit):
                bootstrap.main()
        lock.assert_not_called()

    def test_cli_install_accepts_fresh_output_without_exposing_private_state(self):
        destination = Path(self.directory.name) / "safe-artifact"
        with patch("sys.argv", ["bootstrap-argocd.py", "install", "--output", str(destination)]), patch.object(bootstrap, "STATE", self.output), patch.object(bootstrap.LOCAL, "operation_lock", return_value=nullcontext()), patch.object(bootstrap, "install") as install:
            bootstrap.main()
        install.assert_called_once_with(destination.resolve())
        self.assertTrue(destination.is_dir())


class CRDReadinessTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.logs = Path(self.directory.name)
        self.clock = 0
        for target, name, value in [(bootstrap.time, "monotonic", lambda: self.clock),
                                    (bootstrap.time, "sleep", self.advance)]:
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sleep_durations = []

    def advance(self, seconds):
        self.sleep_durations.append(seconds)
        self.clock += seconds

    def condition(self, status):
        return "CRD name=appprojects.argoproj.io\n" + ("CONDITION type=Established status=" + status + "\n" if status else "")

    def test_absent_then_false_then_true_conditions_are_polled_and_recorded(self):
        with patch.object(bootstrap.LOCAL, "kube", side_effect=[self.condition(None), self.condition("False"), self.condition("True")]) as kube:
            bootstrap.wait_for_crd("appprojects.argoproj.io", self.logs)
        self.assertEqual(kube.call_count, 3)
        self.assertEqual(self.sleep_durations, [1, 1])
        history = (self.logs / "appprojects.argoproj.io-established.txt").read_text()
        self.assertIn("status=False", history)
        self.assertIn("status=True", history)
        self.assertNotIn("-o json", " ".join(kube.call_args.args))

    def test_permanently_absent_or_false_conditions_timeout_at_original_deadline(self):
        for status in (None, "False"):
            with self.subTest(status=status):
                self.clock = 0
                self.sleep_durations = []
                starts = []
                def pending(*args, **kwargs):
                    starts.append(self.clock)
                    self.assertLessEqual(kwargs["timeout"], min(20, 120 - self.clock))
                    request = next(value.split("=", 1)[1] for value in args if value.startswith("--request-timeout="))
                    self.assertLessEqual(float(request.removesuffix("s")), min(10, 120 - self.clock))
                    self.clock += 0.25
                    return self.condition(status)
                with patch.object(bootstrap.LOCAL, "kube", side_effect=pending):
                    with self.assertRaisesRegex(RuntimeError, "Established within 120s"):
                        bootstrap.wait_for_crd("appprojects.argoproj.io", self.logs)
                self.assertEqual(self.clock, 120)
                self.assertTrue(starts)
                self.assertTrue(all(0 < duration <= 1 for duration in self.sleep_durations))

    def test_forbidden_api_error_fails_immediately_without_retry(self):
        with patch.object(bootstrap.LOCAL, "kube", side_effect=RuntimeError("Forbidden: insufficient permission")) as kube:
            with self.assertRaisesRegex(RuntimeError, "^Forbidden: insufficient permission$"):
                bootstrap.wait_for_crd("appprojects.argoproj.io", self.logs)
        self.assertEqual(kube.call_count, 1)
        self.assertEqual(self.sleep_durations, [])
        self.assertIn("Forbidden", (self.logs / "appprojects.argoproj.io-established.txt").read_text())

    def test_unknown_crd_name_is_rejected_before_any_api_call(self):
        with patch.object(bootstrap.LOCAL, "kube") as kube:
            with self.assertRaisesRegex(RuntimeError, "Unsupported ArgoCD CRD"):
                bootstrap.wait_for_crd("unrelated.example.com", self.logs)
        kube.assert_not_called()


if __name__ == "__main__":
    unittest.main()
