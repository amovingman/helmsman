"""Focused evidence guards; these tests never access a cluster or run k6."""
import copy
from contextlib import nullcontext
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from unittest.mock import patch
from pathlib import Path
import unittest


PATH = Path(__file__).resolve().parents[2] / "scripts/test-rollout.py"
SPEC = importlib.util.spec_from_file_location("rollout", PATH)
rollout = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rollout)


def summary(requests=2250):
    return {"metrics": {
        "iterations": {"values": {"count": requests}},
        "business_requests": {"values": {"count": requests}},
        "business_successes": {"values": {"count": requests}},
        "business_failures": {"values": {"count": 0}},
        "request_timeouts": {"values": {"count": 0}},
        "http_req_failed": {"values": {"rate": 0}},
        "checks": {"values": {"rate": 1, "passes": requests, "fails": 0}},
        "http_req_duration{workload:order-read}": {"values": {"p(99)": 12.5}},
    }}


class EvidenceGuards(unittest.TestCase):
    def test_accepts_exact_complete_traffic_and_zero_optional_drops(self):
        result = rollout.validate_summary(summary(), expected=2250)
        self.assertEqual(result["businessRequests"], 2250)
        self.assertEqual(result["p99Milliseconds"], 12.5)
        self.assertEqual(result["droppedIterations"], 0)

    def test_rollout_accepts_only_one_complete_boundary_iteration(self):
        result = rollout.validate_summary(summary(2251), expected=2250, allow_boundary=True)
        self.assertEqual(result["businessRequests"], 2251)
        self.assertEqual(result["completedIterations"], 2251)
        self.assertEqual(result["boundaryExtraIteration"], 1)
        with self.assertRaises(rollout.RolloutError):
            rollout.validate_summary(summary(11), expected=10)

    def test_boundary_allowance_does_not_hide_drops_or_incomplete_iterations(self):
        invalid = [summary(2249), summary(2252)]
        data = summary(2251); data["metrics"]["iterations"]["values"]["count"] = 2250; invalid.append(data)
        data = summary(2251); data["metrics"]["dropped_iterations"] = {"values": {"count": 1}}; invalid.append(data)
        data = summary(2251); del data["metrics"]["iterations"]; invalid.append(data)
        for data in invalid:
            with self.subTest(data=data), self.assertRaises(rollout.RolloutError):
                rollout.validate_summary(data, expected=2250, allow_boundary=True)

    def test_rejects_failures_drops_missing_samples_and_missing_metrics(self):
        bad = []
        for name, key, value in [("business_failures", "count", 1), ("request_timeouts", "count", 1), ("http_req_failed", "rate", .1), ("checks", "fails", 1), ("checks", "passes", 0), ("checks", "rate", .9), ("business_requests", "count", 2249), ("business_successes", "count", 2249)]:
            data = summary(); data["metrics"][name]["values"][key] = value; bad.append(data)
        data = summary(); data["metrics"]["dropped_iterations"] = {"values": {"count": 1}}; bad.append(data)
        data = summary(); del data["metrics"]["business_requests"]; bad.append(data)
        for data in bad:
            with self.subTest(data=data), self.assertRaises(rollout.RolloutError):
                rollout.validate_summary(data, expected=2250)

    def test_credentials_are_redacted_across_command_outputs(self):
        safe = rollout.sanitize("prefix credential-value v1.payload.signature suffix", ["credential-value"])
        self.assertNotIn("credential-value", safe)
        self.assertNotIn("v1.payload.signature", safe)

    def test_wrong_cluster_context_stops_before_resource_reads_or_mutation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "kubeconfig"; config.write_text("not read by this mock")
            output = root / "evidence"
            with patch.object(rollout.LOCAL, "KUBECONFIG", config), patch.object(rollout.LOCAL, "operation_lock", return_value=nullcontext()), patch.dict(os.environ, {"DEMO_PASSWORD": "fixture-secret", "KUBECONFIG": str(config)}), patch.object(sys, "argv", ["test-rollout.py", "--image", "helmsman/gateway:next", "--output", str(output)]), patch.object(rollout.Recorder, "run", return_value="production-context") as command, patch.object(rollout.Recorder, "events", side_effect=AssertionError("unrelated cluster read")) as events:
                with self.assertRaises(rollout.RolloutError):
                    rollout.main()
            command.assert_called_once_with(["kubectl", "--kubeconfig", str(config), "--context", "kind-helmsman", "config", "current-context"])
            events.assert_not_called()
            result = json.loads((output / "result.json").read_text())
            self.assertEqual(result["status"], "failed")
            self.assertIn("kind-helmsman", result["error"])

    def test_command_failures_preserve_each_safe_diagnostic(self):
        error = subprocess.CompletedProcess([], 1, stdout="", stderr="fixture-secret v1.payload.signature")
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            recorder = rollout.Recorder(output, ["fixture-secret"])
            with patch.object(rollout.subprocess, "run", return_value=error):
                for _ in range(2):
                    with self.assertRaises(rollout.RolloutError):
                        recorder.run(["kubectl", "version"])
            files = sorted(output.glob("command-error-*.txt"))
            self.assertEqual(len(files), 2)
            for path in files:
                self.assertNotIn("fixture-secret", path.read_text())
                self.assertNotIn("v1.payload.signature", path.read_text())

    def test_normalizes_only_docker_hub_familiar_name_rules(self):
        self.assertEqual(rollout.canonical_image("gateway:v1"), "docker.io/library/gateway:v1")
        self.assertEqual(rollout.canonical_image("docker.io/gateway:v1"), "docker.io/library/gateway:v1")
        self.assertEqual(rollout.canonical_image("index.docker.io/helmsman/gateway:v1"), "docker.io/helmsman/gateway:v1")
        self.assertNotEqual(rollout.canonical_image("registry.example/helmsman/gateway:v1"), rollout.canonical_image("helmsman/gateway:v1"))
        self.assertNotEqual(rollout.canonical_image("docker.io/library/helmsman/gateway:v1"), rollout.canonical_image("helmsman/gateway:v1"))

    def test_candidate_must_own_exact_tag_and_have_real_digest_evidence(self):
        for status in [{"id": "sha256:" + "a" * 64, "repoTags": ["other/gateway:next"], "repoDigests": []}, {"id": "not-a-digest", "repoTags": ["docker.io/helmsman/gateway:next"], "repoDigests": []}]:
            with self.subTest(status=status), self.assertRaises(rollout.RolloutError):
                rollout.candidate_identity({"status": status}, "helmsman/gateway:next")

    def test_namespace_owner_is_verified_against_local_record(self):
        recorder = rollout.Recorder(Path("unused"), [])
        with patch.object(rollout.LOCAL, "owned_cluster", return_value={"runId": "expected-owner"}), patch.object(recorder, "kubectl", return_value=json.dumps({"metadata": {"labels": {"helmsman.dev/local-owner": "other-owner"}}})):
            with self.assertRaises(rollout.RolloutError):
                rollout.verify_owner(recorder)

    def test_requires_distinct_ready_runtime_image_identity(self):
        before = {"deployments": [{"name": "gateway", "containers": [{"name": "gateway", "image": "helmsman/gateway:before"}]}], "pods": [{"name": "old", "service": "gateway", "deleting": False, "containers": [{"name": "gateway", "image": "helmsman/gateway:before", "imageID": "docker.io/library/import-before@sha256:" + "a" * 64, "ready": True}]}]}
        after = {"deployments": [{"name": "gateway", "generation": 2, "observedGeneration": 2, "replicas": 2, "updatedReplicas": 2, "availableReplicas": 2, "readyReplicas": 2, "containers": [{"name": "gateway", "image": "helmsman/gateway:after"}]}], "pods": [{"name": name, "service": "gateway", "deleting": False, "containers": [{"name": "gateway", "image": "helmsman/gateway:after", "imageID": "docker.io/library/import-2026-11-25@sha256:" + "b" * 64, "ready": True}]} for name in ["new-1", "new-2"]]}
        expected = rollout.candidate_identity({"status": {"id": "sha256:" + "c" * 64, "repoTags": ["docker.io/helmsman/gateway:after"], "repoDigests": ["docker.io/library/import-2026-11-25@sha256:" + "b" * 64]}}, "helmsman/gateway:after")
        rollout.validate_image_change(before, after, "helmsman/gateway:after", expected)
        normalized = copy.deepcopy(after)
        for pod in normalized["pods"]:
            pod["containers"][0]["image"] = "docker.io/helmsman/gateway:after"
        rollout.validate_image_change(before, normalized, "helmsman/gateway:after", expected)
        for wrong in ["docker.io/unrelated/gateway:after", "docker.io/helmsman/gateway:wrong", "registry.example/helmsman/gateway:after"]:
            invalid = copy.deepcopy(after)
            invalid["pods"][0]["containers"][0]["image"] = wrong
            with self.subTest(image=wrong), self.assertRaises(rollout.RolloutError):
                rollout.validate_image_change(before, invalid, "helmsman/gateway:after", expected)
        invalid = copy.deepcopy(after)
        invalid["pods"][0]["containers"][0]["imageID"] = "containerd://sha256:" + "a" * 64
        with self.assertRaises(rollout.RolloutError):
            rollout.validate_image_change(before, invalid, "helmsman/gateway:after", expected)
        same_candidate = copy.deepcopy(expected)
        same_candidate["acceptedRuntimeDigests"].append("sha256:" + "a" * 64)
        with self.assertRaises(rollout.RolloutError):
            rollout.validate_image_change(before, after, "helmsman/gateway:after", same_candidate)
        for digest in ["c", "d"]:
            invalid = copy.deepcopy(after)
            invalid["pods"][0]["containers"][0]["imageID"] = "sha256:" + digest * 64
            with self.subTest(digest=digest), self.assertRaises(rollout.RolloutError):
                rollout.validate_image_change(before, invalid, "helmsman/gateway:after", expected)
        invalid = copy.deepcopy(after); invalid["deployments"][0]["updatedReplicas"] = 1
        with self.assertRaises(rollout.RolloutError):
            rollout.validate_image_change(before, invalid, "helmsman/gateway:after", expected)


if __name__ == "__main__":
    unittest.main()
