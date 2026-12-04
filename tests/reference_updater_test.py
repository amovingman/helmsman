"""Behavior and refusal checks for semantic deployment-reference updates."""
import base64
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location('reference_updater_under_test', ROOT / 'scripts/update-image-references.py')
UP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(UP)


class ReferenceUpdaterTests(unittest.TestCase):
    def setUp(self):
        (ROOT / '.cache').mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix='reference-unit-', dir=ROOT / '.cache')
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.repo = self.base / 'seed'
        self.repo.mkdir()
        self.git = UP.Git(UP.git_environment('fixture', str(self.base / 'origin.git')))
        self.git.run(self.repo, 'init', '--initial-branch=main')
        for name in ('go.mod', '.dockerignore', 'containers/base-images.json'):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('fixture ' + name + '\n')
        for service in UP.SERVICES:
            folder = self.repo / 'services' / service
            folder.mkdir(parents=True)
            (folder / 'Dockerfile').write_text('FROM scratch\n')
            (folder / 'main.go').write_text('package main\n')
        self.git.run(self.repo, 'add', '.')
        self.git.run(self.repo, 'commit', '-m', 'fixture source')
        self.sha = self.git.text(self.repo, 'rev-parse', 'HEAD')
        inputs = UP.build_inputs(self.repo)
        self.release = {'schemaVersion': 1, 'status': 'published', 'runId': 'fixture',
                        'source': {'gitSha': self.sha, 'dirty': False, **inputs},
                        'buildInputs': {'revision': self.sha, **inputs},
                        'platform': 'linux/arm64', 'repositoryPrefix': '127.0.0.1:5000/helmsman',
                        'tag': 'sha-' + self.sha + '-arm64', 'images': []}
        for index, service in enumerate(UP.SERVICES):
            digest = 'sha256:' + hashlib.sha256(('image-' + service).encode()).hexdigest()
            config = 'sha256:' + hashlib.sha256(('config-' + service).encode()).hexdigest()
            self.release['images'].append({'service': service, 'localReference': 'helmsman-publication/fixture/' + service + ':candidate',
                                           'digest': digest, 'configDigest': config,
                                           'reference': self.release['repositoryPrefix'] + '-' + service + '@' + digest})
        self.release_file, self.proof_file = self.base / 'release.json', self.base / 'verification.json'
        self.write_proof()
        self.remote = self.base / 'origin.git'
        self.git.run(None, 'clone', '--bare', '--no-local', str(self.repo), str(self.remote))
        self.git.run(self.repo, 'remote', 'add', 'origin', str(self.remote))

    def write_proof(self):
        self.release_file.write_text(UP.serialize(self.release))
        self.proof = {'status': 'passed', 'pull': True,
                      'manifestSha256': hashlib.sha256(self.release_file.read_bytes()).hexdigest(),
                      **{key: self.release[key] for key in ('source', 'platform', 'repositoryPrefix', 'tag')},
                      'initiallyAbsentReferences': [image['reference'] for image in self.release['images']],
                      'verifiedImages': [{'service': image['service'], 'reference': image['reference'],
                                          'repositoryDigest': image['reference'], 'configDigest': image['configDigest']}
                                         for image in self.release['images']]}
        self.proof_file.write_text(UP.serialize(self.proof))

    def check_proof(self):
        return UP.validate_proof(self.release_file, self.proof_file)

    def update(self, name='output', **kwargs):
        return UP.run_update(self.release_file, self.proof_file, output=self.base / name,
                             remote=str(self.remote), **kwargs)

    def rejected_proof(self, mutate, message):
        mutate(self.proof)
        self.proof_file.write_text(UP.serialize(self.proof))
        with self.assertRaisesRegex(UP.UpdateError, message):
            self.check_proof()

    def test_validates_full_release(self):
        release, sha = self.check_proof()
        self.assertEqual(release, self.release)
        self.assertEqual(sha, hashlib.sha256(self.release_file.read_bytes()).hexdigest())

    def test_failed_proof_rejected(self):
        self.rejected_proof(lambda proof: proof.update(status='failed'), 'successful fresh-pull')

    def test_candidate_mode_proof_rejected(self):
        self.rejected_proof(lambda proof: proof.update(pull=False), 'fresh-pull')

    def test_exact_manifest_bytes_required(self):
        self.release_file.write_text(self.release_file.read_text() + '\n')
        with self.assertRaisesRegex(UP.UpdateError, 'exact release manifest bytes'):
            self.check_proof()

    def test_six_images_required_even_for_one_service(self):
        self.rejected_proof(lambda proof: proof['verifiedImages'].pop(), 'all six')

    def test_duplicate_verified_service_rejected(self):
        self.rejected_proof(lambda proof: proof['verifiedImages'].__setitem__(1, proof['verifiedImages'][0]), 'six distinct')

    def test_configuration_digest_is_bound(self):
        self.rejected_proof(lambda proof: proof['verifiedImages'][0].update(configDigest='sha256:' + 'f' * 64), 'image identity')

    def test_repository_digest_is_bound(self):
        self.rejected_proof(lambda proof: proof['verifiedImages'][0].update(repositoryDigest='untrusted'), 'image identity')

    def test_proof_source_is_bound(self):
        self.rejected_proof(lambda proof: proof.update(source={}), 'source')

    def test_fresh_absence_is_bound(self):
        self.rejected_proof(lambda proof: proof['initiallyAbsentReferences'].pop(), 'absence')

    def test_dirty_publication_rejected(self):
        self.release['source']['dirty'] = True
        self.write_proof()
        with self.assertRaisesRegex(UP.UpdateError, 'clean source'):
            self.check_proof()

    def test_build_revision_mismatch_rejected(self):
        self.release['buildInputs']['revision'] = 'f' * 40
        self.write_proof()
        with self.assertRaisesRegex(UP.UpdateError, 'build inputs'):
            self.check_proof()

    def test_digest_reference_namespace_cannot_change(self):
        self.release['images'][0]['reference'] = 'evil.example/gateway@' + self.release['images'][0]['digest']
        self.write_proof()
        with self.assertRaises(UP.UpdateError):
            self.check_proof()

    def test_manifest_path_traversal_rejected(self):
        self.release['source']['files']['../outside.go'] = 'e' * 64
        self.write_proof()
        with self.assertRaises(UP.UpdateError):
            self.check_proof()

    def test_selected_services_are_strict(self):
        for value in ('gateway,../orders', 'gateway,gateway', '', ['foreign']):
            with self.subTest(value=value), self.assertRaises(UP.UpdateError):
                UP.selected_services(value)
        self.assertEqual(UP.selected_services('orders,gateway'), ['gateway', 'orders'])

    def test_fixture_remote_boundary(self):
        for remote in ('https://github.com/amovingman/Helmsman.git', 'ssh://example/repo', '/tmp/unowned', 'file://example/repo'):
            with self.subTest(remote=remote), self.assertRaises(UP.UpdateError):
                UP.validate_remote(remote, 'fixture')
        self.assertEqual(UP.validate_remote(self.remote.as_uri(), 'fixture'), str(self.remote))

    def test_github_remote_must_be_exact(self):
        for remote in ('https://github.com/amovingman/helmsman.git', 'https://user:secret@github.com/amovingman/Helmsman.git',
                       'git@github.com:amovingman/Helmsman.git', UP.GITHUB_REMOTE + '/other'):
            with self.subTest(remote=remote), self.assertRaises(UP.UpdateError):
                UP.validate_remote(remote, 'github')

    def github_context(self):
        return {'PATH': os.environ['PATH'], 'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'amovingman/Helmsman',
                'GITHUB_REF': 'refs/heads/main', 'GITHUB_EVENT_NAME': 'push',
                'GH_WRITE_USERNAME': 'x-access-token', 'GH_WRITE_TOKEN': 'temporary-secret-test-value'}

    def test_untrusted_github_context_rejected(self):
        for key, value in [('GITHUB_ACTIONS', 'false'), ('GITHUB_REPOSITORY', 'fork/Helmsman'),
                           ('GITHUB_REF', 'refs/pull/5/merge'), ('GITHUB_EVENT_NAME', 'pull_request_target'),
                           ('GH_WRITE_TOKEN', ''), ('GH_WRITE_USERNAME', '')]:
            context = self.github_context()
            context[key] = value
            with self.subTest(key=key), self.assertRaises(UP.UpdateError):
                UP.git_environment('github', UP.GITHUB_REMOTE, context)

    def test_auth_only_in_child_environment(self):
        context = self.github_context()
        context.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='credential.helper', GIT_CONFIG_VALUE_0='evil',
                       GIT_DIR='/outside/.git', GIT_TRACE_CURL='1')
        env = UP.git_environment('github', UP.GITHUB_REMOTE, context)
        token = context['GH_WRITE_TOKEN']
        encoded = base64.b64encode(('x-access-token:' + token).encode()).decode()
        with mock.patch.object(UP.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            UP.Git(env).run(None, 'ls-remote', UP.GITHUB_REMOTE)
        command = run.call_args.args[0]
        self.assertNotIn(token, repr(command))
        self.assertNotIn(encoded, repr(command))
        self.assertNotIn('GH_WRITE_TOKEN', env)
        self.assertNotIn('GIT_DIR', env)
        self.assertNotIn('GIT_TRACE_CURL', env)
        self.assertIn('AUTHORIZATION: basic ' + encoded, env.values())
        self.assertNotIn('evil', env.values())
        self.assertEqual(env['GIT_CONFIG_GLOBAL'], '/dev/null')

    def test_fixture_does_not_inherit_tokens(self):
        env = UP.git_environment('fixture', str(self.remote), self.github_context())
        self.assertNotIn('GH_WRITE_TOKEN', env)
        self.assertFalse(any('AUTHORIZATION' in str(value) for value in env.values()))

    def test_exact_image_values_and_bot_commit(self):
        report = self.update(services=['gateway'])
        self.assertEqual(report['status'], 'passed')
        self.assertEqual(report['changedPaths'], ['deploy/gateway/image-arm64.json', 'deploy/gateway/release-arm64.json'])
        raw = self.git.text(None, '--git-dir', str(self.remote), 'show', 'main:deploy/gateway/image-arm64.json')
        self.assertEqual(json.loads(raw), {'image': {'repository': '127.0.0.1:5000/helmsman-gateway', 'tag': '',
                                                 'digest': self.release['images'][0]['digest']}})
        identity = self.git.text(None, '--git-dir', str(self.remote), 'show', '-s', '--format=%an <%ae>', 'main')
        self.assertEqual(identity, 'github-actions[bot] <41898282+github-actions[bot]@users.noreply.github.com>')
        self.assertNotIn('[skip ci]', self.git.text(None, '--git-dir', str(self.remote), 'log', '-1', '--format=%B'))

    def test_noop_preserves_first_receipt_and_commit(self):
        with mock.patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}):
            first = self.update(services=['orders'])
        self.release['runId'] = 'different-publication-attempt'
        self.write_proof()
        with mock.patch.dict(os.environ, {'GITHUB_RUN_ID': '456'}):
            second = self.update('second', services=['orders'])
        self.assertEqual(second['status'], 'noop')
        self.assertEqual(first['finalGitSha'], second['finalGitSha'])
        self.assertEqual(second['values']['orders']['receipt'], first['values']['orders']['receipt'])
        self.assertEqual(second['values']['orders']['receipt']['publicationRunId'], '123')

    def test_same_source_different_content_rejected(self):
        self.update(services=['gateway'])
        self.release['images'][0]['configDigest'] = 'sha256:' + 'e' * 64
        self.write_proof()
        with self.assertRaisesRegex(UP.UpdateError, 'same source revision'):
            self.update('second', services=['gateway'])

    def test_newer_source_same_image_changes_only_receipt(self):
        first = self.update(services=['gateway'])
        self.git.run(self.repo, 'fetch', 'origin', 'main')
        self.git.run(self.repo, 'merge', '--ff-only', 'origin/main')
        (self.repo / 'README-fixture.md').write_text('Non-production source revision\n')
        self.git.run(self.repo, 'add', 'README-fixture.md')
        self.git.run(self.repo, 'commit', '-m', 'new source without changed production inputs')
        self.git.run(self.repo, 'push', 'origin', 'main')
        source = self.git.text(self.repo, 'rev-parse', 'HEAD')
        self.release['source']['gitSha'] = source
        self.release['buildInputs']['revision'] = source
        self.release['tag'] = 'sha-' + source + '-arm64'
        self.write_proof()
        second = self.update('newer', services=['gateway'])
        self.assertEqual(second['status'], 'passed')
        self.assertEqual(second['changedPaths'], ['deploy/gateway/release-arm64.json'])
        self.assertEqual(second['values']['gateway']['image'], first['values']['gateway']['image'])
        self.assertEqual(second['values']['gateway']['receipt']['sourceGitSha'], source)

    def test_changed_production_fingerprint_rejected(self):
        (self.repo / 'services/gateway/main.go').write_text('package changed\n')
        self.git.run(self.repo, 'add', '.')
        self.git.run(self.repo, 'commit', '-m', 'new production source')
        self.git.run(self.repo, 'push', 'origin', 'main')
        with self.assertRaisesRegex(UP.UpdateError, 'stale relative'):
            self.update(services=['gateway'])
        report = json.loads((self.base / 'output/result.json').read_text())
        self.assertEqual(report['status'], 'failed')

    def test_source_must_be_real_ancestor(self):
        self.release['source']['gitSha'] = 'f' * 40
        self.release['buildInputs']['revision'] = 'f' * 40
        self.release['tag'] = 'sha-' + 'f' * 40 + '-arm64'
        self.write_proof()
        with self.assertRaisesRegex(UP.UpdateError, 'ancestry'):
            self.update(services=['gateway'])

    def test_existing_stale_or_incomparable_receipt_rejected(self):
        self.update(services=['gateway'])
        clone = self.base / 'receipts'
        self.git.run(None, 'clone', str(self.remote), str(clone))
        receipt = clone / 'deploy/gateway/release-arm64.json'
        value = json.loads(receipt.read_text())
        value['sourceGitSha'] = 'e' * 40
        receipt.write_text(UP.serialize(value))
        ancestry = mock.Mock()
        ancestry.ancestor.return_value = False
        with self.assertRaisesRegex(UP.UpdateError, 'Stale or incomparable'):
            UP.prepare_updates(clone, self.release, 'f' * 64, ['gateway'], ancestry)

    def test_deployment_symlinks_rejected(self):
        (self.repo / 'deploy').mkdir()
        (self.repo / 'deploy/gateway').symlink_to(self.base, target_is_directory=True)
        with self.assertRaisesRegex(UP.UpdateError, 'symlink'):
            UP.prepare_updates(self.repo, self.release, 'f' * 64, ['gateway'], self.git)

    def test_production_symlink_rejected(self):
        source = self.repo / 'services/gateway/main.go'
        source.unlink()
        source.symlink_to(self.repo / 'go.mod')
        with self.assertRaisesRegex(UP.UpdateError, 'regular file'):
            UP.build_inputs(self.repo)

    def test_output_must_be_fresh_and_project_scoped(self):
        with self.assertRaises(UP.UpdateError):
            UP.fresh_output(self.base)
        with self.assertRaises(UP.UpdateError):
            UP.fresh_output('/tmp/helmsman-reference-unowned-output')

    def test_unrelated_callback_mutation_refused(self):
        def mutate(attempt, repo, base):
            (repo / 'unrelated.txt').write_text('unexpected')
        with self.assertRaisesRegex(UP.UpdateError, 'changed before push'):
            self.update(services=['gateway'], on_prepared=mutate)
        self.assertEqual(self.git.text(None, '--git-dir', str(self.remote), 'rev-parse', 'main'), self.sha)

    def test_policy_rejection_is_not_retried(self):
        hook = self.remote / 'hooks/pre-receive'
        hook.parent.mkdir(exist_ok=True)
        hook.write_text('#!/bin/sh\necho branch-policy-denied >&2\nexit 1\n')
        hook.chmod(0o755)
        with self.assertRaisesRegex(UP.UpdateError, 'Push rejected'):
            self.update(services=['gateway'])
        report = json.loads((self.base / 'output/result.json').read_text())
        self.assertEqual(len(report['attempts']), 1)
        self.assertEqual(report['attempts'][0]['pushResult'], 'rejected')

    def test_serialize_is_deterministic(self):
        self.assertEqual(UP.serialize({'b': 1, 'a': 2}), UP.serialize({'a': 2, 'b': 1}))
        self.assertTrue(UP.serialize({}).endswith('\n'))


if __name__ == '__main__':
    unittest.main()
