"""Real Git rollback rehearsal; no registry, Kubernetes, or remote writes."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from release_fixture import write_release_pair

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('prepare_rollback', ROOT / 'scripts/prepare-rollback.py')
ROLLBACK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ROLLBACK)


def git(repo, *args):
    return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false',
        '-c', 'user.name=Rollback Test', '-c', 'user.email=rollback@example.invalid', '-C', str(repo), *args],
        text=True, stderr=subprocess.PIPE).strip()


class RollbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls.folder.name).resolve()
        cls.seed = cls.root / 'source'
        cls.seed.mkdir()
        stages = write_release_pair(cls.seed, ROLLBACK.VERIFY.DEPLOY.UPDATE)
        cls.baseline_source, cls.baseline = stages['baseline']
        _, cls.release = stages['released']
        (cls.seed / 'human.txt').write_text('later human change must survive\n')
        git(cls.seed, 'add', 'human.txt')
        git(cls.seed, 'commit', '-m', 'later human edit')
        cls.tip = git(cls.seed, 'rev-parse', 'HEAD')

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_real_revert_restores_receipts_preserves_human_edit_and_source_checkout(self):
        output = self.root / 'passing'
        (self.seed / 'uncommitted.txt').write_text('preserve uncommitted work\n')
        before = git(self.seed, 'status', '--porcelain')
        result = ROLLBACK.prepare(self.seed, self.release, self.tip, output)
        self.assertEqual(result['status'], 'passed')
        clone = Path(result['preparedClone'])
        self.assertEqual(git(clone, 'remote'), '')
        self.assertEqual(git(clone, 'status', '--porcelain'), '')
        self.assertEqual((clone / 'human.txt').read_text(), 'later human change must survive\n')
        self.assertEqual(git(self.seed, 'rev-parse', 'HEAD'), self.tip)
        self.assertEqual(git(self.seed, 'status', '--porcelain'), before)
        for name in ROLLBACK.VERIFY.OBSERVE.SERVICES:
            self.assertEqual(result['restoredImages'][name]['sourceGitSha'], self.baseline_source)
        self.assertEqual(len(result['restoredPaths']), 12)
        self.assertFalse(result['pushed'])
        self.assertEqual(json.loads((output / 'result.json').read_text())['status'], 'passed')

    def test_non_reference_commit_is_refused_and_failure_preserved(self):
        output = self.root / 'bad-path'
        with self.assertRaises(RuntimeError):
            ROLLBACK.prepare(self.seed, self.tip, self.tip, output)
        self.assertEqual(json.loads((output / 'result.json').read_text())['status'], 'failed')

    def test_deployment_must_be_in_base_history(self):
        output = self.root / 'not-ancestor'
        with self.assertRaises(RuntimeError):
            ROLLBACK.prepare(self.seed, self.release, self.baseline, output)
        self.assertEqual(json.loads((output / 'result.json').read_text())['status'], 'failed')

    def test_existing_evidence_is_never_overwritten(self):
        output = self.root / 'existing'
        output.mkdir()
        (output / 'result.json').write_text('original')
        with self.assertRaises(RuntimeError):
            ROLLBACK.prepare(self.seed, self.release, self.tip, output)
        self.assertEqual((output / 'result.json').read_text(), 'original')

    def test_abbreviated_or_named_revisions_are_refused(self):
        for index, revision in enumerate(['main', '--all', self.release[:7]]):
            output = self.root / ('invalid-' + str(index))
            with self.assertRaises(RuntimeError):
                ROLLBACK.prepare(self.seed, revision, self.tip, output)
            self.assertEqual(json.loads((output / 'result.json').read_text())['status'], 'failed')

    def test_newer_reference_edit_is_not_overwritten(self):
        source = self.root / 'stale-source'
        git(self.root, 'clone', '--no-local', str(self.seed), str(source))
        path = source / 'deploy/gateway/image-amd64.json'
        path.write_text(path.read_text() + '\n')
        git(source, 'add', 'deploy/gateway/image-amd64.json')
        git(source, 'commit', '-m', 'newer reference edit')
        newer = git(source, 'rev-parse', 'HEAD')
        output = self.root / 'stale-references'
        with self.assertRaisesRegex(RuntimeError, 'stale rollback'):
            ROLLBACK.prepare(source, self.release, newer, output)
        self.assertEqual(git(source, 'rev-parse', 'HEAD'), newer)

    def test_receipt_only_change_cannot_be_used_as_a_release(self):
        source = self.root / 'receipt-source'
        git(self.root, 'clone', '--no-local', str(self.seed), str(source))
        path = source / 'deploy/gateway/release-amd64.json'
        path.write_text(path.read_text() + '\n')
        git(source, 'add', 'deploy/gateway/release-amd64.json')
        git(source, 'commit', '-m', 'receipt-only update')
        revision = git(source, 'rev-parse', 'HEAD')
        with self.assertRaisesRegex(RuntimeError, 'must change together'):
            ROLLBACK.prepare(source, revision, revision, self.root / 'receipt-only')


if __name__ == '__main__':
    unittest.main()
