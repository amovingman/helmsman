"""Render the root and shared chart without Docker, Kubernetes or registry access."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HELM = str(ROOT / ".tools/platform/bin/helm")
ROOT_CHART = ROOT / "deploy/argocd/apps"
SERVICE_CHART = ROOT / "charts/helmsman-service"
SERVICES = ("gateway", "auth", "users", "orders", "inventory", "notifications")
FINGERPRINT = "e" * 64


def documents(raw):
    return [doc for doc in json.loads(subprocess.check_output(
        ["ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load_stream(STDIN.read))"],
        input=raw, text=True)) if doc]


class ReferenceChartTests(unittest.TestCase):
    def render_root(self, mode=None, architecture="arm64", pull_secret=""):
        args = [HELM, "template", "helmsman-root", str(ROOT_CHART), "--set-string", "imageArchitecture=" + architecture,
                "--set-string", "sourceFingerprint=" + FINGERPRINT]
        if mode is not None:
            args += ["--set-string", "imageMode=" + mode]
        if pull_secret:
            args += ["--set-string", "imagePullSecret=" + pull_secret]
        result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        apps = documents(result.stdout)
        self.assertEqual({app["metadata"]["name"] for app in apps}, {"helmsman-" + service for service in SERVICES})
        self.assertEqual(len(apps), 6)
        return apps

    def render_child(self, service, helm, overlay=None):
        args = [HELM, "template", helm["releaseName"], str(SERVICE_CHART)]
        for value_file in helm["valueFiles"]:
            value_path = SERVICE_CHART / value_file
            args += ["--values", str(overlay if value_path.suffix == ".json" and overlay else value_path)]
        for parameter in helm.get("parameters", []):
            args += ["--set-string", parameter["name"] + "=" + parameter["value"]]
        return subprocess.run(args, cwd=ROOT, capture_output=True, text=True)

    def test_default_local_profile_uses_prepared_fingerprint_for_all_six_services(self):
        for app in self.render_root():
            service = app["metadata"]["name"].removeprefix("helmsman-")
            helm = app["spec"]["source"]["helm"]
            self.assertEqual(helm["valueFiles"], ["../../deploy/" + service + "/values.yaml"])
            result = self.render_child(service, helm)
            self.assertEqual(result.returncode, 0, result.stderr)
            deployment = next(doc for doc in documents(result.stdout) if doc["kind"] == "Deployment")
            self.assertEqual(deployment["spec"]["template"]["spec"]["containers"][0]["image"],
                             "helmsman/" + service + ":gitops-arm64-" + FINGERPRINT[:12])
            self.assertNotIn("imagePullSecrets", deployment["spec"]["template"]["spec"])

    def test_published_digest_file_wins_without_local_tag_override_for_all_six(self):
        with tempfile.TemporaryDirectory() as directory:
            for index, app in enumerate(self.render_root("published", "amd64")):
                service = app["metadata"]["name"].removeprefix("helmsman-")
                helm = app["spec"]["source"]["helm"]
                self.assertEqual(helm["valueFiles"], ["../../deploy/" + service + "/values.yaml", "../../deploy/" + service + "/image-amd64.json"])
                self.assertFalse(helm.get("ignoreMissingValueFiles", False))
                self.assertFalse(any(entry["name"].startswith("image.") for entry in helm.get("parameters", [])))
                expected = "ghcr.io/example/helmsman-" + service + "@sha256:" + str(index + 1) * 64
                overlay = Path(directory) / (service + ".json")
                overlay.write_text(json.dumps({"image": {"repository": expected.split("@")[0], "tag": "", "digest": expected.split("@")[1]}}))
                result = self.render_child(service, helm, overlay)
                self.assertEqual(result.returncode, 0, result.stderr)
                rendered = documents(result.stdout)
                deployment = next(doc for doc in rendered if doc["kind"] == "Deployment")
                self.assertEqual(deployment["spec"]["template"]["spec"]["containers"][0]["image"], expected)
                self.assertNotIn("imagePullSecrets", deployment["spec"]["template"]["spec"])
                self.assertEqual(deployment["spec"]["selector"]["matchLabels"]["app.kubernetes.io/instance"], service)
                if service == "gateway":
                    config = next(doc for doc in rendered if doc["kind"] == "ConfigMap")
                    self.assertEqual(config["data"]["READ_HEADER_TIMEOUT"], "5s")

    def test_optional_namespace_secret_reaches_all_six_published_pod_specs(self):
        with tempfile.TemporaryDirectory() as directory:
            for app in self.render_root("published", "amd64", "helmsman-ghcr-pull"):
                service = app["metadata"]["name"].removeprefix("helmsman-")
                helm = app["spec"]["source"]["helm"]
                self.assertIn({"name": "imagePullSecrets[0].name", "value": "helmsman-ghcr-pull", "forceString": True}, helm["parameters"])
                overlay = Path(directory) / (service + ".json")
                overlay.write_text(json.dumps({"image": {"repository": "ghcr.io/example/helmsman-" + service, "tag": "", "digest": "sha256:" + "a" * 64}}))
                result = self.render_child(service, helm, overlay)
                self.assertEqual(result.returncode, 0, result.stderr)
                deployment = next(doc for doc in documents(result.stdout) if doc["kind"] == "Deployment")
                self.assertEqual(deployment["spec"]["template"]["spec"]["imagePullSecrets"], [{"name": "helmsman-ghcr-pull"}])

    def test_local_profile_does_not_forward_registry_secret_parameter(self):
        for app in self.render_root("local", pull_secret="helmsman-ghcr-pull"):
            parameters = app["spec"]["source"]["helm"]["parameters"]
            self.assertFalse(any(entry["name"].startswith("imagePullSecrets") for entry in parameters))

    def test_shared_chart_rejects_empty_digest_and_tag_and_invalid_secret_names(self):
        args = [HELM, "template", "gateway", str(SERVICE_CHART), "--values", str(ROOT / "deploy/gateway/values.yaml")]
        invalid = ({"image": {"tag": "", "digest": ""}}, {"imagePullSecrets": [{"name": "Bad_Name"}]},
                   {"imagePullSecrets": [{"name": ""}]}, {"imagePullSecrets": [{"name": "pull", "password": "must-not-render"}]})
        with tempfile.TemporaryDirectory() as directory:
            for overrides in invalid:
                with self.subTest(overrides=overrides):
                    overlay = Path(directory) / "invalid.json"
                    overlay.write_text(json.dumps(overrides))
                    result = subprocess.run([*args, "--values", str(overlay)], cwd=ROOT, capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)

    def test_published_architecture_controls_required_file_and_missing_file_fails(self):
        for app in self.render_root("published", "arm64"):
            service = app["metadata"]["name"].removeprefix("helmsman-")
            helm = app["spec"]["source"]["helm"]
            self.assertEqual(helm["valueFiles"][-1], "../../deploy/" + service + "/image-arm64.json")
            # A guaranteed absent override exercises Helm's default strict file behavior.
            with tempfile.TemporaryDirectory() as directory:
                result = self.render_child(service, helm, Path(directory) / "missing.json")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("missing.json", result.stderr)

    def test_schema_rejects_unknown_image_mode(self):
        result = subprocess.run([HELM, "template", "test", str(ROOT_CHART), "--set-string", "imageMode=latest"],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("imageMode", result.stderr)


if __name__ == "__main__":
    unittest.main()
