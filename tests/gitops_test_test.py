"""GitOps observer/fixture guards; these tests never contact Kubernetes or Docker."""
import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("gitops_test", Path(__file__).resolve().parents[1] / "scripts/test-gitops.py")
gitops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gitops)


def application(name, revision="a" * 40):
    return {"metadata": {"name": name, "namespace": "argocd"},
            "spec": {"source": {"repoURL": gitops.CLUSTER_REPO, "targetRevision": "main"},
                     "syncPolicy": {"automated": {"enabled": True, "prune": True, "selfHeal": True}}},
            "status": {"sync": {"status": "Synced", "revision": revision}, "health": {"status": "Healthy"}}}


class GitOpsTests(unittest.TestCase):
    def test_all_apps_require_exact_revision_and_child_health(self):
        apps = [application(name) for name in gitops.APP_NAMES]
        self.assertTrue(gitops.apps_ready(apps, "a" * 40, gitops.CLUSTER_REPO))
        for change in [lambda data: data.pop(),
                       lambda data: data[-1]["status"]["sync"].update(revision="b" * 40),
                       lambda data: data[-1]["status"]["health"].update(status="Progressing"),
                       lambda data: data[-1]["spec"]["syncPolicy"]["automated"].update(selfHeal=False),
                       lambda data: data[-1]["spec"]["source"].update(repoURL="https://github.com/example/repo")]:
            changed = copy.deepcopy(apps)
            change(changed)
            self.assertFalse(gitops.apps_ready(changed, "a" * 40, gitops.CLUSTER_REPO))

    def test_available_replicas_with_stale_observed_generation_is_not_ready(self):
        deploy = {"metadata": {"generation": 9}, "spec": {"replicas": 2},
                  "status": {"observedGeneration": 8, "readyReplicas": 2, "availableReplicas": 2, "updatedReplicas": 2}}
        self.assertFalse(gitops.deployment_ready(deploy))
        deploy["status"]["observedGeneration"] = 9
        self.assertTrue(gitops.deployment_ready(deploy))
        deploy["status"]["updatedReplicas"] = 1
        self.assertFalse(gitops.deployment_ready(deploy))

    def test_origin_must_match_exact_loopback_fixture_and_source_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / ".cache/fixture/source"
            repo.mkdir(parents=True)
            state = {"sourcePath": str(repo), "hostRepoURL": "http://127.0.0.1:12345/helmsman.git", "clusterRepoURL": gitops.CLUSTER_REPO}
            gitops.validate_fixture_paths(repo, state, root)
            for url in ["https://github.com/user/Helmsman", "http://127.0.0.1.example.org:12345/helmsman.git",
                        "http://user:password@127.0.0.1:12345/helmsman.git", "http://0.0.0.0:12345/helmsman.git"]:
                with self.subTest(url=url), self.assertRaises(gitops.GitOpsError):
                    gitops.validate_fixture_paths(repo, dict(state, hostRepoURL=url), root)
            with self.assertRaises(gitops.GitOpsError):
                gitops.validate_fixture_paths(root, dict(state, sourcePath=str(root)), root)

    def test_snapshot_excludes_environment_and_source_credentials(self):
        app = application("helmsman-gateway")
        app["spec"]["source"]["helm"] = {"parameters": [{"name": "password", "value": "private-value"}, {"name": "config.READ_HEADER_TIMEOUT", "value": "6s"}]}
        app["spec"]["password"] = "private-value"
        app["spec"]["source"]["repoURL"] = "https://user:password@example.com/repo"
        app["status"]["sync"]["comparedTo"] = {"source": {"secret": "private-value"}}
        app["status"]["conditions"] = [{"type": "ComparisonError", "message": "failed https://user:password@example.com/repo"}]
        result = str(gitops.application_snapshot(app))
        self.assertNotIn("private-value", result)
        self.assertNotIn("user:password", result)
        self.assertIn("6s", result)

    def test_linked_git_metadata_cannot_mutate_real_project_branch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "source"
            source.mkdir()
            (source / ".git").write_text("gitdir: ../actual-project/.git/worktrees/source\n")
            with self.assertRaises(gitops.GitOpsError):
                gitops.validate_git_directory(source, root / "actual-project/.git/worktrees/source")
            (source / ".git").unlink()
            (source / ".git").mkdir()
            gitops.validate_git_directory(source, source / ".git")

    def test_mutation_allowlist_rejects_secrets_before_any_external_call(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = gitops.Runner(Path(folder))
            with patch.object(runner, "ownership") as ownership, patch.object(runner, "kube") as kube:
                with self.assertRaises(gitops.GitOpsError):
                    runner.mutate("secret", "helmsman-auth", "delete")
                ownership.assert_not_called()
                kube.assert_not_called()

    def test_timeout_preserves_last_observation_and_failed_stage(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = gitops.Runner(Path(folder), timeout=0)
            with patch.object(runner, "snapshot", return_value={"state": "still-progressing"}), self.assertRaises(gitops.GitOpsError):
                runner.wait("fixture-timeout", lambda _: False)
            self.assertIn("still-progressing", (Path(folder) / "fixture-timeout.json").read_text())
            self.assertEqual(runner.stages[-1]["status"], "failed")

    def test_timeout_scalar_edit_is_exact_and_refuses_duplicates(self):
        self.assertEqual(gitops.timeout_values("gatewayReadHeaderTimeout: 5s\nother: x\n", "6s"),
                         "gatewayReadHeaderTimeout: 6s\nother: x\n")
        for value in ["other: 5s\n", "gatewayReadHeaderTimeout: 5s\ngatewayReadHeaderTimeout: 5s\n"]:
            with self.assertRaises(gitops.GitOpsError):
                gitops.timeout_values(value, "6s")


if __name__ == "__main__":
    unittest.main()
