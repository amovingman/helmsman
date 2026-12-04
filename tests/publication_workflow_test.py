"""Check publication trust boundaries and promotion ordering without CI calls."""
import ast
import fnmatch
import json
from pathlib import Path
import re
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflow-examples/images.yml"


def load_workflow():
    raw = subprocess.check_output([
        "ruby", "-ryaml", "-rjson", "-e",
        "puts JSON.generate(YAML.load_file(ARGV[0], aliases: true))", str(WORKFLOW)
    ], text=True)
    return json.loads(raw)


def expression_matches(expression, repository, ref, event):
    """Evaluate the workflow's actual simple condition for representative events."""
    expression = expression.replace("github.repository", "repository").replace("github.ref", "ref").replace("github.event_name", "event")
    expression = expression.replace("&&", " and ").replace("||", " or ").strip()
    parsed = ast.parse(expression, mode="eval")
    allowed = (ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.Compare, ast.Eq,
               ast.NotEq, ast.Name, ast.Load, ast.Constant)
    if any(not isinstance(node, allowed) for node in ast.walk(parsed)):
        raise AssertionError("Unexpected publication expression syntax")
    return eval(compile(parsed, str(WORKFLOW), "eval"), {"__builtins__": {}},
                {"repository": repository, "ref": ref, "event": event})


class PublicationWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = load_workflow()
        cls.jobs = cls.workflow["jobs"]

    def test_only_relevant_changes_trigger_automatic_builds(self):
        events = self.workflow["on"]
        self.assertEqual(set(events), {"push", "pull_request", "workflow_dispatch"})
        self.assertEqual(events["push"]["branches"], ["main"])
        patterns = events["push"]["paths"]
        self.assertEqual(patterns, events["pull_request"]["paths"])
        for path in ("services/gateway/Dockerfile", "services/auth/handler/handler.go",
                     "services/users/main.go", "services/orders/main.go",
                     "services/inventory/main.go", "services/notifications/main.go",
                     "internal/telemetry/metrics.go", "go.mod", "go.sum", ".dockerignore",
                     "containers/base-images.json", ".github/workflows/images.yml",
                     "scripts/publish-images.py", "scripts/local-cluster.py", "tests/publication_verify_test.py"):
            with self.subTest(path=path):
                self.assertTrue(any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns))
        for path in ("README.md", "docs/delivery.md", "deploy/gateway/values.yaml", "charts/helmsman-service/values.yaml"):
            with self.subTest(path=path):
                self.assertFalse(any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns))

    def test_only_trusted_main_events_can_publish(self):
        condition = self.jobs["publish"]["if"]
        cases = [
            ("amovingman/Helmsman", "refs/heads/main", "push", True),
            ("amovingman/Helmsman", "refs/heads/main", "workflow_dispatch", True),
            ("amovingman/Helmsman", "refs/pull/12/merge", "pull_request", False),
            ("amovingman/Helmsman", "refs/heads/main", "pull_request", False),
            ("fork/Helmsman", "refs/heads/main", "push", False),
            ("amovingman/Helmsman", "refs/heads/topic", "workflow_dispatch", False),
            ("amovingman/Helmsman", "refs/heads/topic", "push", False),
        ]
        for repository, ref, event, expected in cases:
            with self.subTest(repository=repository, ref=ref, event=event):
                self.assertIs(expression_matches(condition, repository, ref, event), expected)
        self.assertNotIn("always", condition)

    def test_registry_scope_is_separated_by_job(self):
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(self.jobs), {"build-test", "publish", "pull-test", "update-deploy", "verify-deploy"})
        self.assertEqual(self.jobs["build-test"]["permissions"], {"contents": "read"})
        self.assertEqual(self.jobs["publish"]["permissions"], {"contents": "read", "packages": "write"})
        self.assertEqual(self.jobs["pull-test"]["permissions"], {"contents": "read", "packages": "read"})
        self.assertEqual(self.jobs["update-deploy"]["permissions"], {"contents": "write", "packages": "read"})
        self.assertEqual(self.jobs["verify-deploy"]["permissions"], {"contents": "read", "packages": "read"})
        for name, job in self.jobs.items():
            self.assertEqual(job["env"]["DOCKER_HOST"], "unix:///var/run/docker.sock")
            steps_with_tokens = [step for step in job["steps"] if "GHCR_TOKEN" in step.get("env", {})]
            self.assertEqual(len(steps_with_tokens), 0 if name in {"build-test", "update-deploy"} else 1)
            for step in steps_with_tokens:
                self.assertEqual(step["env"], {"GHCR_TOKEN": "${{ secrets.GITHUB_TOKEN }}", "GHCR_USERNAME": "${{ github.actor }}"})
                self.assertNotIn("TOKEN", step["run"])
        self.assertFalse(self.workflow["concurrency"]["cancel-in-progress"])

    def test_failed_build_cannot_upload_promotable_archive(self):
        build = self.jobs["build-test"]
        steps = build["steps"]
        quality = next(index for index, step in enumerate(steps) if step.get("run") == "make check")
        candidate_build = next(index for index, step in enumerate(steps) if "publish-images.py build " in step.get("run", ""))
        promotion = next(index for index, step in enumerate(steps) if step.get("id") == "candidate")
        self.assertLess(quality, candidate_build)
        self.assertLess(candidate_build, promotion)
        self.assertNotIn("if", steps[promotion])
        self.assertEqual(steps[promotion]["with"]["if-no-files-found"], "error")
        self.assertEqual(self.jobs["publish"]["needs"], "build-test")
        self.assertEqual(build["outputs"]["candidate-artifact-id"], "${{ steps.candidate.outputs.artifact-id }}")

    def test_publish_promotes_exact_artifact_without_rebuild(self):
        steps = self.jobs["publish"]["steps"]
        downloads = [step for step in steps if step.get("uses", "").startswith("actions/download-artifact@")]
        self.assertEqual(len(downloads), 1)
        self.assertEqual(downloads[0]["with"]["artifact-ids"], "${{ needs.build-test.outputs.candidate-artifact-id }}")
        self.assertEqual(downloads[0]["with"]["path"], ".cache/publication-build")
        commands = "\n".join(step.get("run", "") for step in steps)
        self.assertIn("publish-images.py publish", commands)
        self.assertIn("--input .cache/publication-build", commands)
        self.assertIn("--repository-prefix ghcr.io/amovingman/helmsman", commands)
        self.assertNotRegex(commands, r"docker\s+build|publish-images\.py\s+build")
        self.assertNotIn("deploy/", commands)
        self.assertNotIn("git push", commands)

    def test_fresh_runner_pulls_exact_release_artifact_after_publication(self):
        pull = self.jobs["pull-test"]
        self.assertEqual(pull["needs"], "publish")
        self.assertEqual(pull["runs-on"], "ubuntu-24.04")
        downloads = [step for step in pull["steps"] if step.get("uses", "").startswith("actions/download-artifact@")]
        self.assertEqual(len(downloads), 1)
        self.assertEqual(downloads[0]["with"]["artifact-ids"], "${{ needs.publish.outputs.release-artifact-id }}")
        commands = "\n".join(step.get("run", "") for step in pull["steps"])
        self.assertIn("publish-images.py pull-test", commands)
        self.assertIn("--manifest .cache/publication-publish/release.json", commands)
        self.assertNotRegex(commands, r"docker\s+(build|load)|publish-images\.py\s+build")
        self.assertNotIn("publication-build", json.dumps(pull))

    def test_actions_are_immutable_and_checkout_does_not_keep_credentials(self):
        for job in self.jobs.values():
            for step in job["steps"]:
                if "uses" not in step:
                    continue
                self.assertRegex(step["uses"], r"^actions/[a-z-]+@[0-9a-f]{40}$")
                if step["uses"].startswith("actions/checkout@"):
                    self.assertIs(step["with"]["persist-credentials"], False)
                if step["uses"].startswith("actions/download-artifact@"):
                    self.assertEqual(step["uses"], "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333")
                    self.assertEqual(step["with"]["digest-mismatch"], "error")
                    self.assertNotIn("github-token", step["with"])
                    self.assertNotIn("run-id", step["with"])

    def test_artifacts_are_scoped_to_safe_output_directories(self):
        allowed = {".cache/publication-build", ".cache/publication-publish", ".cache/publication-pull",
                   ".cache/reference-update", ".cache/reference-deployment"}
        for job in self.jobs.values():
            for step in job["steps"]:
                if not step.get("uses", "").startswith("actions/upload-artifact@"):
                    continue
                options = step["with"]
                paths = options["path"].strip().splitlines()
                self.assertIn(paths[0], allowed)
                self.assertTrue(all(path in allowed or path == "!.cache/publication-build/images.tar" for path in paths))
                self.assertIs(options["include-hidden-files"], True)
                self.assertEqual(options["retention-days"], 14)
        build_evidence = next(step for step in self.jobs["build-test"]["steps"] if step.get("if") == "always()")
        self.assertIn("!.cache/publication-build/images.tar", build_evidence["with"]["path"])

    def test_every_run_step_has_valid_shell_syntax(self):
        for job in self.jobs.values():
            for step in job["steps"]:
                if "run" in step:
                    result = subprocess.run(["bash", "-n"], input=step["run"], text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
