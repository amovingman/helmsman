"""Local rollback guards; temporary real Git only, no cluster or remote access."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('local_rollback_test_helper', ROOT / 'scripts/check-local-git-rollback.py')
ROLLBACK = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(ROLLBACK)
VALUES = 'deploy/argocd/apps/values.yaml'


class GitFixture:
    def __init__(self, path):
        self.repo = path;self.after_revert = None
        self.git('init', '--initial-branch=main')
        self.git('config', 'user.name', 'Local rollback test')
        self.git('config', 'user.email', 'rollback@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')
        self.git('config', 'core.hooksPath', os.devnull)
        self.values = path / VALUES;self.values.parent.mkdir(parents=True)
        self.values.write_text('gatewayReadHeaderTimeout: 5s\nother: unchanged\n')
        (path / 'unrelated.txt').write_text('keep\n')
        self.git('add', '.');self.git('commit', '-m', 'baseline')
        self.baseline = self.git('rev-parse', 'HEAD').strip()
        self.values.write_text(self.values.read_text().replace('5s', '6s'))
        self.git('add', VALUES);self.git('commit', '-m', 'configuration release')
        self.release = self.git('rev-parse', 'HEAD').strip()

    def git(self, *args):
        env = {k:v for k,v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
        result = subprocess.run(['git', '-C', str(self.repo), *args], env=env, text=True, capture_output=True, timeout=10)
        if result.returncode:raise RuntimeError('Temporary Git fixture command failed')
        if args[:2] == ('revert', '--no-commit') and self.after_revert:self.after_revert()
        return result.stdout


class LocalRollbackTests(unittest.TestCase):
    def test_only_canonical_loopback_fixture_urls_are_allowed(self):
        self.assertEqual(ROLLBACK.validate_loopback('http://127.0.0.1:42111/helmsman.git'), 'http://127.0.0.1:42111/helmsman.git')
        for value in ['https://github.com/amovingman/Helmsman.git', 'http://localhost:42111/helmsman.git',
                      'https://127.0.0.1:42111/helmsman.git', 'http://user:password@127.0.0.1:42111/helmsman.git',
                      'http://127.0.0.1:42111/helmsman.git?token=private', 'http://127.0.0.1:42111/helmsman.git#ref',
                      'http://127.0.0.1:42111/helmsman.git?', 'http://127.0.0.1:0/helmsman.git',
                      'http://127.0.0.1:42111/other.git', ' http://127.0.0.1:42111/helmsman.git']:
            with self.subTest(value=value), self.assertRaises(RuntimeError):ROLLBACK.validate_loopback(value)

    def test_fixture_target_must_match_owned_ignored_source_and_never_real_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder);repo = root / '.cache/helmsman-gitops/source-owned';repo.mkdir(parents=True)
            fixture = {'sourcePath': str(repo), 'hostRepoURL': 'http://127.0.0.1:42111/helmsman.git',
                       'clusterRepoURL': 'http://helmsman-git.helmsman-git.svc.cluster.local/helmsman.git'}
            ROLLBACK.validate_target(repo, fixture, root)
            for wrong in [root, root / '.cache', root / '.cache/helmsman-gitops', root / '.cache/another-source']:
                with self.subTest(wrong=wrong), self.assertRaises(RuntimeError):ROLLBACK.validate_target(wrong, fixture, root)
            outside = root / 'outside';outside.mkdir()
            linked = root / '.cache/helmsman-gitops/linked';linked.symlink_to(outside)
            with self.assertRaises(RuntimeError):ROLLBACK.validate_target(linked, dict(fixture, sourcePath=str(linked)), root)

    def test_real_git_revert_restores_exact_baseline_index_tree_and_only_allowed_path(self):
        with tempfile.TemporaryDirectory() as folder:
            git = GitFixture(Path(folder))
            result = ROLLBACK.prepare_revert(git, git.baseline, git.release)
            self.assertEqual(result['baselineTree'], result['revertedIndexTree'])
            self.assertEqual(result['revertedIndexTree'], git.git('rev-parse', git.baseline + '^{tree}').strip())
            self.assertEqual(result['changedPaths'], [VALUES])
            self.assertEqual(git.git('rev-parse', 'HEAD').strip(), git.release)
            self.assertIn('gatewayReadHeaderTimeout: 5s', git.values.read_text())
            git.git('commit', '-m', 'actual revert')
            self.assertNotIn(git.git('rev-parse', 'HEAD').strip(), {git.baseline, git.release})
            self.assertEqual(git.git('rev-parse', 'HEAD^{tree}').strip(), result['baselineTree'])

    def test_unrelated_release_changes_are_refused_before_any_revert(self):
        with tempfile.TemporaryDirectory() as folder:
            git = GitFixture(Path(folder));(git.repo / 'unrelated.txt').write_text('unexpected\n')
            git.git('add', 'unrelated.txt');git.git('commit', '--amend', '--no-edit');git.release = git.git('rev-parse', 'HEAD').strip()
            with self.assertRaisesRegex(RuntimeError, 'allowed path'):ROLLBACK.prepare_revert(git, git.baseline, git.release)
            self.assertIn('6s', git.values.read_text());self.assertEqual(git.git('status', '--porcelain'), '')

    def test_configuration_release_refuses_late_working_tree_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            git = GitFixture(Path(folder));git.git('reset', '--hard', git.baseline)
            git.values.write_text(git.values.read_text() + 'someone-elses-change: true\n')
            with self.assertRaisesRegex(RuntimeError, 'clean'):ROLLBACK.prepare_release(git, git.baseline)
            self.assertIn('someone-elses-change', git.values.read_text());self.assertNotIn('6s', git.values.read_text())
            git.git('restore', '--', VALUES)
            ROLLBACK.prepare_release(git, git.baseline)
            self.assertIn('6s', git.values.read_text())
            self.assertEqual(git.git('diff', '--name-only').splitlines(), [VALUES])

    def test_dirty_input_and_tampered_revert_tree_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            git = GitFixture(Path(folder));git.values.write_text(git.values.read_text() + 'dirty: true\n')
            with self.assertRaisesRegex(RuntimeError, 'clean'):ROLLBACK.prepare_revert(git, git.baseline, git.release)
            git.git('restore', '--', VALUES)
            def tamper():
                git.values.write_text(git.values.read_text() + 'unintended: true\n');git.git('add', VALUES)
            git.after_revert = tamper
            with self.assertRaisesRegex(RuntimeError, 'exact baseline tree'):ROLLBACK.prepare_revert(git, git.baseline, git.release)

    def test_revert_rejects_a_different_head_or_wrong_parent(self):
        with tempfile.TemporaryDirectory() as folder:
            git = GitFixture(Path(folder));git.git('commit', '--allow-empty', '-m', 'unexpected later commit')
            with self.assertRaisesRegex(RuntimeError, 'HEAD'):ROLLBACK.prepare_revert(git, git.baseline, git.release)
            with self.assertRaisesRegex(RuntimeError, 'parent'):
                ROLLBACK.prepare_revert(git, git.baseline, git.git('rev-parse', 'HEAD').strip())

    def pod_state(self):
        deployments, pods = [], []
        for index, name in enumerate(['auth', 'users', 'inventory', 'notifications', 'orders', 'gateway']):
            reference = 'sha256:' + str(index + 1) * 64
            deployments.append({'metadata': {'name': name}, 'spec': {'template': {'spec': {'containers': [{'name': name, 'image': reference}]}}}})
            for replica in range(2 if name == 'gateway' else 1):
                pods.append({'metadata': {'name': name + '-' + str(replica), 'labels': {'app.kubernetes.io/name': name}},
                             'spec': {'containers': [{'name': name, 'image': reference}]},
                             'status': {'phase': 'Running', 'containerStatuses': [{'name': name, 'ready': True, 'imageID': 'containerd://' + reference}]}})
        return {'deployments': deployments}, pods

    def test_canonical_runtime_identity_ignores_container_runtime_prefix_but_rejects_changed_or_unready_pods(self):
        state, pods = self.pod_state();first, records = ROLLBACK.image_identity(state, pods)
        self.assertEqual(len(first), 6);self.assertEqual(len(records), 7)
        changed = copy.deepcopy(pods)
        for pod in changed:
            image = pod['status']['containerStatuses'][0]
            image['imageID'] = 'docker-pullable://local/service@' + image['imageID'].split('://')[1]
        self.assertEqual(ROLLBACK.image_identity(state, changed)[0], first)
        for mutate in [lambda p:p[0]['status']['containerStatuses'][0].update(ready=False),
                       lambda p:p[-1]['status']['containerStatuses'][0].update(imageID='containerd://sha256:' + 'f' * 64),
                       lambda p:p[0]['status']['containerStatuses'][0].update(imageID='mutable:latest'),
                       lambda p:p.append(copy.deepcopy(p[-1])),
                       lambda p:p.__setitem__(-2, copy.deepcopy(p[-1]))]:
            invalid = copy.deepcopy(pods);mutate(invalid)
            with self.assertRaises(RuntimeError):ROLLBACK.image_identity(state, invalid)

    def test_business_failure_saves_redacted_output_once_without_secret_arguments(self):
        with tempfile.TemporaryDirectory() as folder:
            password, token = 'private-fixture-password', 'v1.' + 'a' * 24 + '.' + 'b' * 32
            runner = ROLLBACK.SafeRunner(Path(folder), {'DEMO_PASSWORD': password, 'AUTH_SIGNING_KEY': 'private-signing-key'},
                                        {password, token, 'private-signing-key'})
            completed = subprocess.CompletedProcess([], 1, 'output ' + password, 'error Bearer ' + token)
            with patch.object(ROLLBACK.subprocess, 'run', return_value=completed) as run:
                with self.assertRaisesRegex(RuntimeError, 'baseline-business failed'):ROLLBACK.business(runner, 'baseline')
            self.assertEqual(run.call_count, 1)
            raw = ''.join(path.read_text() for path in Path(folder).glob('*.txt'))
            self.assertIn('[REDACTED]', raw);self.assertNotIn(password, raw);self.assertNotIn(token, raw)
            args = run.call_args.args[0]
            self.assertNotIn(password, ' '.join(args));self.assertNotIn(token, ' '.join(args))

    def test_git_environment_discards_inherited_metadata_and_disables_remote_redirects(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = ROLLBACK.SafeRunner(Path(folder), {'GIT_DIR': '/unrelated', 'GIT_INDEX_FILE': '/unrelated-index', 'PATH': '/bin'}, set())
            runner.repo = Path(folder)
            with patch.object(ROLLBACK.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
                runner.git('status', '--porcelain')
            self.assertNotIn('GIT_DIR', run.call_args.kwargs['env']);self.assertNotIn('GIT_INDEX_FILE', run.call_args.kwargs['env'])
            args = run.call_args.args[0]
            self.assertIn('http.followRedirects=false', args);self.assertIn('http.proxy=', args)

    def test_shared_snapshot_writer_receives_already_redacted_diagnostic_text(self):
        with tempfile.TemporaryDirectory() as folder:
            secret = 'private-condition-message'
            runner = ROLLBACK.SafeRunner(Path(folder), {}, {secret})
            def snapshot(instance):
                instance.latest = {'application': {'message': secret}, 'count': 7}
                return {'raw': 'predicate input'}
            with patch.object(ROLLBACK.GITOPS.Runner, 'snapshot', snapshot):
                self.assertEqual(runner.snapshot(), {'raw': 'predicate input'})
            self.assertEqual(runner.latest, {'application': {'message': '[REDACTED]'}, 'count': 7})

    def test_three_stage_orchestration_creates_a_real_release_and_new_exact_tree_revert(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder);repo = root / 'repo';repo.mkdir();output = root / 'evidence';output.mkdir()
            class LocalFixture(GitFixture):
                def preflight(self, source):return self.git('rev-parse', 'HEAD').strip()
                def ownership(self):pass
                def check_origin(self):pass
                def get(self, *args, **kwargs):
                    return {'items': [{'metadata': {'name': 'owned-kind'}, 'status': {'nodeInfo': {'architecture': 'arm64', 'kubeletVersion': 'v1.36.4'}, 'capacity': {'cpu': '4'}}}]}
                def write(self, name, value):(self.output / name).write_text(json.dumps(value))
                def commit_push(self, message, paths):
                    self.git('add', '--', *map(str, paths));self.git('commit', '-m', message)
                    self.local_commits.append(self.git('rev-parse', 'HEAD').strip())
                    return self.local_commits[-1], time.monotonic()
            fixture = LocalFixture(repo);fixture.git('reset', '--hard', fixture.baseline)
            fixture.output = output;fixture.local_commits = []
            baseline_checksums = {name: 'a' * 64 for name in ROLLBACK.GITOPS.SERVICES}
            def observed(runner, label, revision, timeout, **kwargs):
                self.assertIn('gatewayReadHeaderTimeout: ' + timeout, fixture.values.read_text())
                return {'gitSha': revision, 'checksums': baseline_checksums, 'canonicalImages': {'witness': 'unchanged'}, 'label': label}
            result = {'verifiedStages': []}
            with patch.object(ROLLBACK, 'stage', side_effect=observed) as stage:
                ROLLBACK.execute(fixture, repo, result)
            self.assertEqual([call.args[1] for call in stage.call_args_list], ['baseline', 'release', 'rollback'])
            self.assertEqual(len(set(result[key] for key in ['baselineGitSha', 'releaseGitSha', 'rollbackGitSha'])), 3)
            self.assertEqual(fixture.git('rev-parse', 'HEAD^{tree}').strip(), fixture.git('rev-parse', fixture.baseline + '^{tree}').strip())
            self.assertEqual(fixture.git('rev-parse', 'HEAD^').strip(), result['releaseGitSha'])
            self.assertEqual(len(fixture.local_commits), 2)
            self.assertTrue(result['exactBaselineTreeRestored']);self.assertTrue(result['allCanonicalRuntimeImagesUnchanged'])
            self.assertEqual(fixture.git('status', '--porcelain'), '')


if __name__ == '__main__':unittest.main()
