"""Promotion must refuse failed, changed or unauthorized candidates before push."""
from contextlib import nullcontext
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('publication_promotion', Path(__file__).resolve().parents[1] / 'scripts/publish-images.py')
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)
CHECK_PACKAGE_SCOPE = publisher.check_package_scope


def private_package(service='gateway'):
    return {'name': 'helmsman-' + service, 'package_type': 'container', 'visibility': 'private',
            'url': 'https://api.github.com/users/amovingman/packages/container/helmsman-' + service,
            'owner': {'login': 'amovingman'}, 'repository': {'full_name': 'amovingman/Helmsman'}}


class PromotionBoundaryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.folder = self.root / 'candidate'
        self.output = self.root / 'publication'
        self.folder.mkdir()
        self.output.mkdir()
        self.git_sha = 'a' * 40
        self.run_id = 'b' * 32
        files = {'go.mod': 'd' * 64}
        fingerprint = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        self.manifest = {'schemaVersion': 1, 'status': 'built', 'repositoryPrefix': publisher.GHCR_PREFIX,
                         'source': {'gitSha': self.git_sha, 'fingerprint': fingerprint, 'files': files, 'dirty': False},
                         'buildInputs': {'revision': self.git_sha, 'fingerprint': fingerprint, 'files': files},
                         'verificationSources': publisher.verification_sources(),
                         'platform': 'linux/amd64', 'runId': self.run_id, 'tag': 'sha-' + self.git_sha + '-amd64', 'images': []}
        for index, service in enumerate(publisher.SERVICES):
            self.manifest['images'].append({'service': service, 'localReference': 'helmsman-publication/' + self.run_id + '/' + service + ':candidate',
                                            'configDigest': 'sha256:' + format(index + 1, '064x'), 'buildImageId': 'sha256:' + format(index + 11, '064x')})
        self.write('candidate.json', self.manifest)
        (self.folder / 'images.tar').write_bytes(b'an explicitly fake tested archive; never loaded by these tests')
        self.proof = {'status': 'passed', 'candidateSha256': publisher.file_hash(self.folder / 'candidate.json'),
                      'archiveSha256': publisher.file_hash(self.folder / 'images.tar'), 'sourceGitSha': self.git_sha, 'platform': 'linux/amd64',
                      'configDigests': {image['service']: image['configDigest'] for image in self.manifest['images']}}
        self.write('proof.json', self.proof)
        self.write('pretest/result.json', {'status': 'passed', 'manifestSha256': self.proof['candidateSha256']})
        self.write('pretest/runtime/result.json', {'status': 'passed'})
        self.proof['pretestSha256'] = publisher.file_hash(self.folder / 'pretest/result.json')
        self.proof['runtimeSha256'] = publisher.file_hash(self.folder / 'pretest/runtime/result.json')
        self.write('proof.json', self.proof)
        checker = patch.object(publisher.LOCAL, 'assert_build_inputs')
        self.inputs_check = checker.start()
        self.addCleanup(checker.stop)
        scope = patch.object(publisher, 'check_package_scope', return_value=None)
        self.package_scope = scope.start()
        self.addCleanup(scope.stop)
        self.commands = []
        self.image_changes = {}
        self.env = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'amovingman/Helmsman', 'GITHUB_REF': 'refs/heads/main',
                    'GITHUB_EVENT_NAME': 'push', 'GITHUB_SHA': self.git_sha}

    def write(self, name, value):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, sort_keys=True) + '\n')

    def seal_candidate_again(self):
        """Update hashes only to reach independent downstream validation guards."""
        self.write('candidate.json', self.manifest)
        self.proof['candidateSha256'] = publisher.file_hash(self.folder / 'candidate.json')
        self.write('pretest/result.json', {'status': 'passed', 'manifestSha256': self.proof['candidateSha256']})
        self.proof['pretestSha256'] = publisher.file_hash(self.folder / 'pretest/result.json')
        self.proof['runtimeSha256'] = publisher.file_hash(self.folder / 'pretest/runtime/result.json')
        self.write('proof.json', self.proof)

    def fake_run(self, command, **kwargs):
        self.commands.append(command)
        return subprocess.CompletedProcess(command, 0, '', '')

    def inspection(self, reference):
        image = next(image for image in self.manifest['images'] if image['localReference'] == reference)
        data = {'Id': image['configDigest'], 'Os': 'linux', 'Architecture': 'amd64',
                'Config': {'User': '65532:65532', 'Labels': {'org.opencontainers.image.source': publisher.SOURCE_URL,
                           'org.opencontainers.image.revision': self.git_sha, 'io.helmsman.publication.inputs': self.manifest['source']['fingerprint']}}}
        if reference in self.image_changes:
            self.image_changes[reference](data)
        return data

    def assert_guard_before_any_docker_or_login(self, message):
        self.inputs_check.reset_mock()
        with patch.object(publisher, 'native_platform') as native, patch.object(publisher, 'registry_auth') as auth, patch.object(publisher, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, message):
                publisher.publish(self.folder, self.output, publisher.GHCR_PREFIX)
        self.inputs_check.assert_not_called()
        native.assert_not_called()
        auth.assert_not_called()
        run.assert_not_called()

    def assert_no_push(self):
        self.assertFalse(any(command[:2] in (['docker', 'push'], ['docker', 'tag']) for command in self.commands))

    def test_failed_proof_pretest_or_runtime_blocks_before_any_docker_or_login(self):
        for name in ('proof.json', 'pretest/result.json', 'pretest/runtime/result.json'):
            with self.subTest(name=name):
                original = (self.folder / name).read_text()
                value = json.loads(original)
                value['status'] = 'failed'
                self.write(name, value)
                self.assert_guard_before_any_docker_or_login('Failed tests block publication')
                (self.folder / name).write_text(original)

    def test_changed_candidate_bytes_or_archive_block_before_any_docker_or_login(self):
        candidate = self.folder / 'candidate.json'
        original = candidate.read_text()
        candidate.write_text(original + '\n')
        self.assert_guard_before_any_docker_or_login('Candidate changed after testing')
        candidate.write_text(original)
        with (self.folder / 'images.tar').open('ab') as stream:
            stream.write(b'changed after testing')
        self.assert_guard_before_any_docker_or_login('archive changed')

    def test_symlinked_promotion_input_is_rejected_before_docker(self):
        archive = self.folder / 'images.tar'
        outside = self.root / 'outside.tar'
        archive.rename(outside)
        archive.symlink_to(outside)
        self.assert_guard_before_any_docker_or_login('linked promotion input')

    def test_proof_platform_source_or_configuration_set_mismatch_blocks_early(self):
        for key, wrong, message in [('platform', 'linux/arm64', 'promotion platform'), ('sourceGitSha', 'e' * 40, 'source Git revision'),
                                     ('configDigests', {}, 'identity set differs')]:
            with self.subTest(key=key):
                original = self.proof[key]
                self.proof[key] = wrong
                self.write('proof.json', self.proof)
                self.assert_guard_before_any_docker_or_login(message)
                self.proof[key] = original
                self.write('proof.json', self.proof)

    def test_foreign_candidate_image_namespace_is_rejected_before_docker(self):
        self.manifest['images'][0]['localReference'] = 'unrelated/image:tag'
        self.seal_candidate_again()
        self.assert_guard_before_any_docker_or_login('outside its owned namespace')

    def test_changed_source_allowlist_or_build_inputs_is_refused(self):
        original = self.manifest['source']['files']['go.mod']
        self.manifest['source']['files']['go.mod'] = 'f' * 64
        self.seal_candidate_again()
        self.assert_guard_before_any_docker_or_login('allowlist does not match')
        self.manifest['source']['files']['go.mod'] = original
        self.manifest['buildInputs'] = dict(self.manifest['buildInputs'], revision='e' * 40)
        self.seal_candidate_again()
        self.assert_guard_before_any_docker_or_login('build inputs differ')

    def test_runtime_evidence_byte_changes_are_refused_after_status_still_passes(self):
        for name in ('pretest/result.json', 'pretest/runtime/result.json'):
            with self.subTest(name=name):
                path = self.folder / name
                original = path.read_text()
                path.write_text(original + '\n')
                self.assert_guard_before_any_docker_or_login('Runtime evidence changed')
                path.write_text(original)

    def test_checkout_source_change_stops_before_native_query_or_login(self):
        self.inputs_check.side_effect = RuntimeError('Build inputs changed during promotion')
        with patch.object(publisher, 'native_platform') as native, patch.object(publisher, 'registry_auth') as auth, patch.object(publisher, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'Build inputs changed'):
                publisher.publish(self.folder, self.output, publisher.GHCR_PREFIX)
        self.inputs_check.assert_called_once_with(self.manifest['buildInputs'])
        native.assert_not_called()
        auth.assert_not_called()
        run.assert_not_called()

    def test_native_platform_mismatch_blocks_before_registry_login_or_load(self):
        with patch.object(publisher, 'native_platform', return_value='linux/arm64'), patch.object(publisher, 'registry_auth') as auth, patch.object(publisher, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'tested native architecture'):
                publisher.publish(self.folder, self.output, publisher.GHCR_PREFIX)
        auth.assert_not_called()
        run.assert_not_called()

    def test_verification_driver_change_blocks_before_native_query_login_or_load(self):
        self.manifest['verificationSources']['scripts/verify-release-images.py'] = 'f' * 64
        self.seal_candidate_again()
        with patch.object(publisher, 'native_platform') as native, patch.object(publisher, 'registry_auth') as auth, patch.object(publisher, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'verification source changed'):
                publisher.publish(self.folder, self.output, publisher.GHCR_PREFIX)
        self.inputs_check.assert_called_once_with(self.manifest['buildInputs'])
        native.assert_not_called()
        auth.assert_not_called()
        run.assert_not_called()

    def test_context_cannot_override_the_explicit_docker_socket(self):
        with patch.dict(os.environ, {'DOCKER_HOST': 'unix:///not-contacted.sock', 'DOCKER_CONTEXT': 'unexpected'}, clear=True), patch.object(publisher, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'Unset DOCKER_CONTEXT'):
                publisher.native_platform()
        run.assert_not_called()

    def test_private_package_metadata_is_projected_to_only_expected_scope(self):
        value = publisher.validate_package_metadata(dict(private_package(), unneeded='discarded'), 'gateway')
        self.assertEqual(value['name'], 'helmsman-gateway')
        self.assertEqual(value['visibility'], 'private')
        self.assertNotIn('unneeded', value)

    def test_package_identity_owner_visibility_and_explicit_repository_must_match(self):
        package = private_package()
        for change, message in [({'name': 'different'}, 'identity'), ({'package_type': 'npm'}, 'identity'),
                                ({'visibility': 'public'}, 'non-private'), ({'visibility': 'internal'}, 'non-private'),
                                ({'owner': {'login': 'another'}}, 'owner'), ({'owner': []}, 'owner'),
                                ({'repository': {'full_name': 'amovingman/Another'}}, 'package|repository|associated'),
                                ({'repository': {'name': 'Another'}}, 'package|repository|associated'),
                                ({'repository': {'full_name': 'amovingman/Helmsman', 'name': 'Another'}}, 'package|repository|associated')]:
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, message):
                publisher.validate_package_metadata(dict(package, **change), 'gateway')

    def test_missing_repository_metadata_is_accepted_without_claiming_association(self):
        package = private_package()
        package.pop('repository')
        for extra in ({}, {'repository': None}):
            with self.subTest(extra=extra):
                result = publisher.validate_package_metadata(dict(package, **extra), 'gateway')
                self.assertEqual(result['repositoryAssociation'], 'not returned')
                self.assertNotEqual(result.get('repository'), 'amovingman/Helmsman')

    def test_explicit_repository_full_name_is_case_insensitive(self):
        value = publisher.validate_package_metadata(dict(private_package(), repository={'full_name': 'AMOVINGMAN/HELMSMAN', 'name': 'HELMSMAN'}), 'gateway')
        self.assertEqual(value['name'], 'helmsman-gateway')
        self.assertEqual(value['visibility'], 'private')

    def test_optional_owner_metadata_is_accepted_when_namespace_url_is_exact(self):
        package = private_package()
        package.pop('owner')
        for extra in ({}, {'owner': None}):
            with self.subTest(extra=extra):
                result = publisher.validate_package_metadata(dict(package, **extra), 'gateway')
                self.assertEqual(result['name'], 'helmsman-gateway')
                self.assertEqual(result['visibility'], 'private')

    def test_foreign_or_missing_package_url_cannot_impersonate_the_namespace(self):
        for wrong in (None, 'https://api.github.com/users/another/packages/container/helmsman-gateway',
                      'https://api.github.com/users/amovingman/packages/container/helmsman-orders',
                      'http://api.github.com/users/amovingman/packages/container/helmsman-gateway'):
            with self.subTest(url=wrong):
                package = dict(private_package(), url=wrong)
                if wrong is None:
                    package.pop('url')
                with self.assertRaisesRegex(RuntimeError, 'identity|[Uu][Rr][Ll]|namespace'):
                    publisher.validate_package_metadata(package, 'gateway')

    def test_present_repository_metadata_cannot_be_malformed(self):
        for malformed in ({}, {'name': 'Helmsman'}, {'full_name': None}, {'full_name': 123}, 'amovingman/Helmsman'):
            with self.subTest(repository=malformed), self.assertRaisesRegex(RuntimeError, 'repository|associated'):
                publisher.validate_package_metadata(dict(private_package(), repository=malformed), 'gateway')

    def test_sixth_nonprivate_package_blocks_before_docker_login_or_load(self):
        replies = [private_package(service) for service in publisher.SERVICES]
        replies[-1]['visibility'] = 'public'
        self.package_scope.side_effect = CHECK_PACKAGE_SCOPE
        with patch.dict(os.environ, self.env, clear=True), patch.object(publisher, 'native_platform', return_value='linux/amd64'), patch.object(publisher, 'package_metadata', side_effect=replies) as lookup, patch.object(publisher, 'registry_auth') as auth, patch.object(publisher, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'non-private'):
                publisher.publish(self.folder, self.output, publisher.GHCR_PREFIX)
        self.assertEqual([call.args[0] for call in lookup.call_args_list], list(publisher.SERVICES))
        auth.assert_not_called()
        run.assert_not_called()
        self.assertFalse((self.output / 'release.json').exists())

    def test_new_packages_are_allowed_only_during_prepublication_scope_check(self):
        path = self.output / 'scope-before.json'
        with patch.object(publisher, 'package_metadata', return_value=None) as lookup:
            result = CHECK_PACKAGE_SCOPE(publisher.GHCR_PREFIX, path)
        self.assertEqual(lookup.call_count, 6)
        self.assertEqual(set(result), set(publisher.SERVICES))
        self.assertTrue(all(value['state'] == 'not found; new packages default private' for value in result.values()))
        self.assertTrue(path.exists())

    def test_postpublication_metadata_must_exist_after_bounded_retries(self):
        with patch.object(publisher, 'package_metadata', return_value=None) as lookup, patch.object(publisher.time, 'sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError, 'Published package metadata is unavailable'):
                CHECK_PACKAGE_SCOPE(publisher.GHCR_PREFIX, self.output / 'scope-after.json', require_exists=True)
        self.assertEqual(lookup.call_count, 6)
        self.assertEqual(sleep.call_count, 5)

    def test_local_registry_never_queries_github_package_metadata(self):
        with patch.object(publisher, 'package_metadata') as lookup:
            self.assertIsNone(CHECK_PACKAGE_SCOPE('127.0.0.1:32768/helmsman', self.output / 'scope-local.json'))
        lookup.assert_not_called()

    def test_untrusted_repository_ref_event_or_revision_cannot_login(self):
        cases = [('GITHUB_ACTIONS', 'false'), ('GITHUB_REPOSITORY', 'someone/else'), ('GITHUB_REF', 'refs/pull/1/merge'),
                 ('GITHUB_EVENT_NAME', 'pull_request'), ('GITHUB_SHA', 'e' * 40)]
        for key, value in cases:
            with self.subTest(key=key), patch.dict(os.environ, dict(self.env, **{key: value}), clear=True), patch.object(publisher, 'native_platform', return_value='linux/amd64'), patch.object(publisher, 'registry_auth') as auth, patch.object(publisher, 'run') as run:
                with self.assertRaisesRegex(RuntimeError, 'GHCR'):
                    publisher.publish(self.folder, self.output, publisher.GHCR_PREFIX)
                auth.assert_not_called()
                run.assert_not_called()

    def test_dirty_candidate_is_not_published_to_ghcr(self):
        self.manifest['source']['dirty'] = True
        self.seal_candidate_again()
        with patch.dict(os.environ, self.env, clear=True), patch.object(publisher, 'native_platform', return_value='linux/amd64'), patch.object(publisher, 'registry_auth') as auth:
            with self.assertRaisesRegex(RuntimeError, 'clean current workflow revision'):
                publisher.publish(self.folder, self.output, publisher.GHCR_PREFIX)
        auth.assert_not_called()

    def test_loaded_platform_configuration_or_source_mismatch_blocks_all_pushes(self):
        image = self.manifest['images'][-1]
        changes = [('platform', lambda value: value.update(Architecture='arm64')),
                   ('configuration', lambda value: value.update(Id='sha256:' + 'f' * 64)),
                   ('source metadata', lambda value: value['Config']['Labels'].update({'org.opencontainers.image.revision': 'e' * 40}))]
        for message, change in changes:
            with self.subTest(message=message):
                self.commands.clear()
                self.image_changes = {image['localReference']: change}
                with patch.dict(os.environ, self.env, clear=True), patch.object(publisher, 'native_platform', return_value='linux/amd64'), patch.object(publisher, 'registry_auth', return_value=nullcontext()), patch.object(publisher, 'run', side_effect=self.fake_run), patch.object(publisher, 'inspect_image', side_effect=self.inspection), patch.object(publisher, 'remote_manifest') as remote:
                    with self.assertRaisesRegex(RuntimeError, message):
                        publisher.publish(self.folder, self.output, publisher.GHCR_PREFIX)
                remote.assert_not_called()
                self.assert_no_push()

    def test_conflicting_sixth_remote_tag_blocks_every_push(self):
        replies = [None] * 5 + [{'digest': 'sha256:' + 'd' * 64, 'configDigest': 'sha256:' + 'f' * 64}]
        with patch.dict(os.environ, self.env, clear=True), patch.object(publisher, 'native_platform', return_value='linux/amd64'), patch.object(publisher, 'registry_auth', return_value=nullcontext()), patch.object(publisher, 'run', side_effect=self.fake_run), patch.object(publisher, 'inspect_image', side_effect=self.inspection), patch.object(publisher, 'remote_manifest', side_effect=replies) as remote:
            with self.assertRaisesRegex(RuntimeError, 'overwrite an existing source tag'):
                publisher.publish(self.folder, self.output, publisher.GHCR_PREFIX)
        self.assertEqual(remote.call_count, 6)
        self.assert_no_push()
        self.assertFalse((self.output / 'release.json').exists())

    def test_missing_remote_metadata_is_not_assumed_to_be_an_absent_image(self):
        for diagnostic in ('unauthorized: authentication required', 'TLS handshake timeout', '403 Forbidden', 'unexpected EOF'):
            with self.subTest(diagnostic=diagnostic), patch.object(publisher, 'run', return_value=subprocess.CompletedProcess([], 1, '', diagnostic)):
                with self.assertRaisesRegex(RuntimeError, 'lookup failed'):
                    publisher.remote_manifest('ghcr.io/amovingman/helmsman-gateway:some-tag', missing_ok=True)

    def test_valid_archive_is_promoted_without_rebuild_and_emits_six_digest_references(self):
        remote_calls = []
        def remote(reference, output=None, missing_ok=False):
            remote_calls.append(reference)
            if missing_ok:
                return None
            service = reference.split(publisher.GHCR_PREFIX + '-', 1)[1].split(':', 1)[0]
            image = next(image for image in self.manifest['images'] if image['service'] == service)
            return {'configDigest': image['configDigest'], 'digest': 'sha256:' + format(publisher.SERVICES.index(service) + 101, '064x')}
        with patch.dict(os.environ, self.env, clear=True), patch.object(publisher, 'native_platform', return_value='linux/amd64'), patch.object(publisher, 'registry_auth', return_value=nullcontext()), patch.object(publisher, 'run', side_effect=self.fake_run), patch.object(publisher, 'inspect_image', side_effect=self.inspection), patch.object(publisher, 'remote_manifest', side_effect=remote):
            result = publisher.publish(self.folder, self.output, publisher.GHCR_PREFIX)
        self.assertEqual(result['status'], 'passed')
        self.assertFalse(any(command[:3] == ['docker', 'buildx', 'build'] for command in self.commands))
        self.assertEqual(len([command for command in self.commands if command[:2] == ['docker', 'push']]), 6)
        release = json.loads((self.output / 'release.json').read_text())
        self.assertEqual(release['status'], 'published')
        self.assertEqual(len(release['images']), 6)
        for image in release['images']:
            self.assertEqual(image['reference'], publisher.GHCR_PREFIX + '-' + image['service'] + '@' + image['digest'])
            self.assertFalse(image['reused'])
        self.assertEqual(len(remote_calls), 12)


if __name__ == '__main__':
    unittest.main()
