"""Guards for the native published-image rollback gate; no cluster access."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
from unittest.mock import patch

from release_fixture import write_release_pair

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('live_rollback', ROOT / 'scripts/check-live-rollback.py')
LIVE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LIVE)


class LiveRollbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.repo = Path(folder.name).resolve()
        stages = write_release_pair(cls.repo, LIVE.UPDATE)
        release_shas = patch.multiple(LIVE, BASELINE=stages['baseline'][1], RELEASED=stages['released'][1])
        release_shas.start()
        cls.addClassCleanup(release_shas.stop)

    def test_fixture_proofs_bind_both_git_commits_and_all_six_images(self):
        pair = LIVE.release_pair(self.repo)
        self.assertEqual(set(pair), {'baseline', 'released'})
        for value in pair.values():
            self.assertEqual(len(value['images']), 6)
            self.assertEqual(len(value['manifestSha256']), 64)
        self.assertTrue(all(pair['baseline']['images'][name]['reference'] != pair['released']['images'][name]['reference']
                            for name in LIVE.OBSERVE.SERVICES))

    def test_context_requires_trusted_main_native_amd64_and_temporary_token(self):
        environment = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'amovingman/Helmsman',
                       'GITHUB_REF': 'refs/heads/main', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
                       'GHCR_TOKEN': 'synthetic-test-token', 'GHCR_USERNAME': 'github-actions[bot]'}
        LIVE.validate_context(environment, 'x86_64')
        LIVE.validate_context(dict(environment, GITHUB_REF='refs/heads/codex/live-gitops-rollback'), 'x86_64')
        for key, value in [('GITHUB_REF', 'refs/heads/topic'), ('GITHUB_EVENT_NAME', 'pull_request'),
                           ('GITHUB_REPOSITORY', 'fork/Helmsman'), ('GHCR_TOKEN', ''), ('GHCR_USERNAME', 'bad\nname')]:
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                LIVE.validate_context(dict(environment, **{key: value}), 'x86_64')
        with self.assertRaises(RuntimeError):
            LIVE.validate_context(environment, 'aarch64')

    def test_restoration_requires_different_release_and_exact_baseline_identity(self):
        pair = LIVE.release_pair(self.repo)
        baseline = pair['baseline']['images']
        released = pair['released']['images']
        LIVE.validate_restoration(baseline, released, copy.deepcopy(baseline))
        for changed in ('reference', 'configDigest', 'sourceGitSha'):
            restored = copy.deepcopy(baseline)
            restored['gateway'][changed] = released['gateway'][changed]
            with self.subTest(changed=changed), self.assertRaises(RuntimeError):
                LIVE.validate_restoration(baseline, released, restored)
        with self.assertRaises(RuntimeError):
            LIVE.validate_restoration(baseline, baseline, baseline)

    def test_fixture_push_checks_ownership_and_origin_before_git_write(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = LIVE.OBSERVE.Runner(Path(folder))
            with patch.object(runner, 'ownership', side_effect=RuntimeError('foreign cluster')), \
                 patch.object(runner, 'check_origin') as origin, patch.object(runner, 'git') as git:
                with self.assertRaises(RuntimeError):
                    LIVE.push_fixture(runner)
                origin.assert_not_called()
                git.assert_not_called()
            with patch.object(runner, 'ownership'), \
                 patch.object(runner, 'check_origin', side_effect=RuntimeError('foreign origin')), \
                 patch.object(runner, 'git') as git:
                with self.assertRaises(RuntimeError):
                    LIVE.push_fixture(runner)
                git.assert_not_called()

    def test_receipt_manifest_mismatch_fails_before_any_cluster_operation(self):
        actual = LIVE.VERIFY.expected_images
        def tampered(*args):
            images = actual(*args)
            images['gateway']['verificationManifestSha256'] = 'f' * 64
            return images
        with patch.object(LIVE.VERIFY, 'expected_images', side_effect=tampered), self.assertRaises(RuntimeError):
            LIVE.release_pair(self.repo)

    def test_timed_out_child_retains_redacted_partial_output_and_failed_journal(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            environment = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'amovingman/Helmsman',
                           'GITHUB_REF': 'refs/heads/main', 'GITHUB_EVENT_NAME': 'workflow_dispatch',
                           'GHCR_TOKEN': 'synthetic-test-token', 'GHCR_USERNAME': 'github-actions[bot]'}
            output = root / '.cache/run'
            timeout = subprocess.TimeoutExpired(['docker'], 180, output=b'partial synthetic-test-token', stderr=b' failure detail')
            with patch.object(sys, 'argv', ['check-live-rollback.py', '--output', str(output)]), \
                 patch.dict(os.environ, environment), patch.object(LIVE.UPDATE, 'ROOT', root), \
                 patch.object(LIVE.platform, 'machine', return_value='x86_64'), \
                 patch.object(LIVE.BOOT.LOCAL, 'STATE', root / 'local'), patch.object(LIVE.BOOT, 'STATE', root / 'gitops'), \
                 patch.object(LIVE.subprocess, 'run', side_effect=timeout), self.assertRaises(RuntimeError):
                LIVE.main()
            text = (output / 'engine-architecture.txt').read_text()
            self.assertIn('partial', text)
            self.assertNotIn('synthetic-test-token', text)
            self.assertIn('[REDACTED]', text)
            self.assertTrue(json.loads((output / 'commands.json').read_text())[0]['timedOut'])
            self.assertEqual(json.loads((output / 'result.json').read_text())['status'], 'failed')


if __name__ == '__main__':
    unittest.main()
