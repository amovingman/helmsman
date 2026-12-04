"""Clone the exact PR merge checkout into independent mutable fixture history."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('pr_reference_fixture', ROOT / 'scripts/test-reference-updates.py')
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)


class PullRequestFixtureTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.source = self.root / 'checkout'
        self.source.mkdir()
        self.git = FIXTURE.UPDATE.Git(FIXTURE.UPDATE.git_environment('fixture', ''))
        self.git.run(self.source, 'init', '--initial-branch=main')
        (self.source / 'baseline.txt').write_text('base main\n')
        self.commit('baseline')
        self.main = self.git.text(self.source, 'rev-parse', 'HEAD')
        self.git.run(self.source, 'checkout', '-b', 'topic')
        (self.source / 'pr-change.txt').write_text('the PR must be tested\n')
        self.commit('PR change')
        self.topic = self.git.text(self.source, 'rev-parse', 'HEAD')
        self.git.run(self.source, 'checkout', 'main')
        (self.source / 'later-main.txt').write_text('upstream main changed\n')
        self.commit('main advanced')
        self.advanced_main = self.git.text(self.source, 'rev-parse', 'HEAD')
        self.git.run(self.source, 'merge', '--no-ff', 'topic', '-m', 'synthetic PR merge')
        self.merge = self.git.text(self.source, 'rev-parse', 'HEAD')
        self.git.run(self.source, 'update-ref', 'refs/remotes/origin/main', self.advanced_main)
        self.git.run(self.source, 'update-ref', 'refs/remotes/pull/1/merge', self.merge)
        self.git.run(self.source, 'checkout', '--detach', self.merge)
        self.git.run(self.source, 'branch', '-D', 'main', 'topic')

    def tearDown(self):
        self.folder.cleanup()

    def commit(self, message):
        self.git.run(self.source, 'add', '.')
        self.git.run(self.source, 'commit', '-m', message)

    def test_detached_pr_merge_without_local_main_is_cloned_at_exact_head(self):
        # Reproduce the old command's concrete failure before checking the fix.
        rejected = self.git.run(None, 'clone', '--no-local', '--single-branch', '--branch', 'main',
                                '--', str(self.source), str(self.root / 'old-clone'), check=False)
        self.assertEqual(rejected.returncode, 128)
        self.assertIn('Remote branch main not found', rejected.stderr)
        destination = self.root / 'seed'
        FIXTURE.clone_source(self.git, self.source, destination, self.merge)
        self.assertEqual(self.git.text(destination, 'branch', '--show-current'), 'main')
        self.assertEqual(self.git.text(destination, 'rev-parse', 'HEAD'), self.merge)
        self.assertEqual((destination / 'pr-change.txt').read_text(), 'the PR must be tested\n')
        self.assertTrue((destination / 'later-main.txt').is_file())
        self.assertEqual(self.git.text(destination, 'rev-parse', '--is-shallow-repository'), 'false')
        self.assertEqual(len(self.git.text(destination, 'rev-list', '--parents', '-n', '1', 'HEAD').split()), 3)
        self.assertFalse((destination / '.git/objects/info/alternates').exists())
        self.assertEqual(self.git.text(self.source, 'rev-parse', 'HEAD'), self.merge)
        self.assertEqual(self.git.text(self.source, 'branch', '--show-current'), '')
        self.assertEqual(self.git.text(self.source, 'for-each-ref', '--format=%(refname)', 'refs/heads'), '')

    def test_named_main_checkout_still_uses_requested_revision(self):
        self.git.run(self.source, 'checkout', '-b', 'main', self.advanced_main)
        destination = self.root / 'seed-main'
        FIXTURE.clone_source(self.git, self.source, destination, self.advanced_main)
        self.assertEqual(self.git.text(destination, 'rev-parse', 'HEAD'), self.advanced_main)
        self.assertFalse((destination / 'pr-change.txt').exists())
        (destination / 'fixture-only.txt').write_text('isolated mutation\n')
        self.git.run(destination, 'add', '.')
        self.git.run(destination, 'commit', '-m', 'fixture only')
        self.assertEqual(self.git.text(self.source, 'rev-parse', 'HEAD'), self.advanced_main)

    def test_stale_local_main_cannot_replace_the_detached_pr_merge(self):
        self.git.run(self.source, 'update-ref', 'refs/heads/main', self.advanced_main)
        destination = self.root / 'seed-with-stale-main'
        FIXTURE.clone_source(self.git, self.source, destination, self.merge)
        self.assertEqual(self.git.text(destination, 'rev-parse', 'HEAD'), self.merge)
        self.assertTrue((destination / 'pr-change.txt').is_file())
        self.assertEqual(self.git.text(self.source, 'rev-parse', 'refs/heads/main'), self.advanced_main)
        self.assertEqual(self.git.text(self.source, 'branch', '--show-current'), '')


if __name__ == '__main__':
    unittest.main()
