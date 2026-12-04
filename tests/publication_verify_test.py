"""Release verification guards use fake process boundaries, never a Docker daemon."""
import copy
import hashlib
import importlib.util
import json
import io
from pathlib import Path
import subprocess
import tempfile
import tarfile
import unittest

SPEC = importlib.util.spec_from_file_location('release_verification', Path(__file__).resolve().parents[1] / 'scripts/verify-release-images.py')
verify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify)


def manifest(published=False):
    revision = 'a' * 40
    result = {'schemaVersion': 1, 'status': 'published' if published else 'built',
              'source': {'gitSha': revision, 'fingerprint': 'b' * 64, 'files': {'go.mod': 'c' * 64}},
              'platform': 'linux/arm64', 'repositoryPrefix': 'ghcr.io/amovingman/helmsman',
              'tag': 'sha-' + revision + '-arm64', 'images': []}
    result['source']['fingerprint'] = hashlib.sha256(json.dumps(result['source']['files'], sort_keys=True).encode()).hexdigest()
    for index, service in enumerate(('gateway', 'auth', 'users', 'orders', 'inventory', 'notifications')):
        image = {'service': service, 'localReference': 'helmsman-publication/run123/' + service + ':candidate',
                 'configDigest': 'sha256:' + str(index + 1) * 64}
        if published:
            image['digest'] = 'sha256:' + str(index + 1) * 64
            image['reference'] = result['repositoryPrefix'] + '-' + service + '@' + image['digest']
        result['images'].append(image)
    return result


def inspection(data, image, containerd=False):
    result = {'Id': image['configDigest'], 'Os': 'linux', 'Architecture': 'arm64', 'Size': 1234,
              'RootFS': {'Type': 'layers', 'Layers': ['sha256:' + 'd' * 64]},
              'RepoDigests': [image['reference']] if image.get('reference') else [],
              'Config': {'User': '65532:65532', 'Env': ['MUST_NOT_SAVE=private-example'],
                         'Labels': {'org.opencontainers.image.source': 'https://github.com/amovingman/Helmsman',
                                    'org.opencontainers.image.revision': data['source']['gitSha'],
                                    'io.helmsman.publication.inputs': data['source']['fingerprint']}}}
    if containerd:
        result['Id'] = 'sha256:' + 'e' * 64
        result['Descriptor'] = {'annotations': {'config.digest': image['configDigest']}}
    return result


class ReleaseVerificationTests(unittest.TestCase):
    def test_manifest_accepts_only_matching_mode_and_six_services(self):
        verify.validate_manifest(manifest(), False)
        verify.validate_manifest(manifest(True), True)
        for data, pull in ((manifest(), True), (manifest(True), False)):
            with self.subTest(pull=pull), self.assertRaises(verify.VerificationError):
                verify.validate_manifest(data, pull)
        data = manifest()
        data['images'][-1] = copy.deepcopy(data['images'][0])
        with self.assertRaises(verify.VerificationError):
            verify.validate_manifest(data, False)

    def test_mutable_or_cross_repository_published_reference_is_rejected(self):
        for reference in ('ghcr.io/amovingman/helmsman-gateway:latest',
                          'ghcr.io/another/repo@sha256:' + '1' * 64,
                          'http://user:password@127.0.0.1:5000/helmsman-gateway@sha256:' + '1' * 64):
            data = manifest(True)
            data['images'][0]['reference'] = reference
            with self.subTest(reference=reference), self.assertRaises(verify.VerificationError):
                verify.validate_manifest(data, True)

    def test_manifest_rejects_unsafe_source_paths_and_non_sha_inputs(self):
        for path in ('../credentials', '/etc/passwd', '.cache/credentials.json', 'internal/../go.mod'):
            data = manifest()
            data['source']['files'] = {path: 'c' * 64}
            with self.subTest(path=path), self.assertRaises(verify.VerificationError):
                verify.validate_manifest(data, False)
        for field, value in (('gitSha', 'main'), ('fingerprint', 'latest')):
            data = manifest()
            data['source'][field] = value
            with self.subTest(field=field), self.assertRaises(verify.VerificationError):
                verify.validate_manifest(data, False)

    def test_manifest_source_allowlist_must_match_its_fingerprint(self):
        data = manifest()
        data['source']['files']['go.mod'] = 'd' * 64
        with self.assertRaises(verify.VerificationError):
            verify.validate_manifest(data, False)

    def test_manifest_rejects_non_loopback_http_registry_and_bad_tag(self):
        for prefix in ('localhost:5000/helmsman', '192.168.1.2:5000/helmsman', 'ghcr.io/another/helmsman', '127.0.0.1:0/helmsman'):
            data = manifest()
            data['repositoryPrefix'] = prefix
            with self.subTest(prefix=prefix), self.assertRaises(verify.VerificationError):
                verify.validate_manifest(data, False)
        data = manifest()
        data['tag'] = 'latest'
        with self.assertRaises(verify.VerificationError):
            verify.validate_manifest(data, False)

    def test_inspection_accepts_classic_and_containerd_configuration_identity(self):
        data = manifest()
        for containerd in (False, True):
            verify.validate_inspection(inspection(data, data['images'][0], containerd), data, data['images'][0])

    def saved_config(self, actual):
        return {'os': actual['Os'], 'architecture': actual['Architecture'],
                'rootfs': {'type': 'layers', 'diff_ids': actual['RootFS']['Layers']},
                'config': {'User': actual['Config']['User'], 'Labels': actual['Config']['Labels'],
                           'Env': ['NEVER_EXPORT=private-image-data']}}

    def archive_executor(self, configuration, *, config_name=None, linked=False, failed=False):
        calls = []
        raw = json.dumps(configuration).encode()
        config_name = config_name or 'blobs/sha256/' + hashlib.sha256(raw).hexdigest()
        def execute(command, **kwargs):
            calls.append(command)
            self.assertEqual(command[:3], ['docker', 'image', 'save'])
            self.assertNotIn('--platform', command)
            if failed:
                return subprocess.CompletedProcess(command, 1, '', 'save failed')
            output = Path(command[command.index('--output') + 1])
            with tarfile.open(output, 'w') as stream:
                manifest_raw = json.dumps([{'Config': config_name, 'RepoTags': None, 'Layers': []}]).encode()
                info = tarfile.TarInfo('manifest.json')
                info.size = len(manifest_raw)
                stream.addfile(info, io.BytesIO(manifest_raw))
                info = tarfile.TarInfo(config_name)
                if linked:
                    info.type = tarfile.SYMTYPE
                    info.linkname = 'elsewhere'
                    stream.addfile(info)
                else:
                    info.size = len(raw)
                    stream.addfile(info, io.BytesIO(raw))
            return subprocess.CompletedProcess(command, 0, '', '')
        return execute, calls, raw

    def test_docker29_configuration_hash_is_derived_from_private_saved_config(self):
        data = manifest(True)
        actual = inspection(data, data['images'][0], True)
        actual['Descriptor'].pop('annotations')
        saved = self.saved_config(actual)
        execute, calls, raw = self.archive_executor(saved)
        digest = verify.resolve_configuration_digest(actual, data['images'][0]['reference'], data['platform'], execute)
        self.assertEqual(digest, 'sha256:' + hashlib.sha256(raw).hexdigest())
        self.assertEqual(len(calls), 1)
        temporary = Path(calls[0][calls[0].index('--output') + 1])
        self.assertFalse(temporary.exists())
        with self.assertRaises(verify.VerificationError):
            verify.config_digest(actual)

    def test_runner_enriches_missing_docker29_annotation_before_safe_export(self):
        data = manifest(True)
        actual = inspection(data, data['images'][0], True)
        actual['Descriptor']['annotations'] = None
        save, calls, raw = self.archive_executor(self.saved_config(actual))
        def process(command, **kwargs):
            if command[:3] == ['docker', 'image', 'inspect']:
                return subprocess.CompletedProcess(command, 0, json.dumps(actual), '')
            return save(command, **kwargs)
        with tempfile.TemporaryDirectory() as folder:
            resolved = verify.Runner(Path(folder), process).inspect(data['images'][0]['reference'], data['platform'])
            self.assertEqual(verify.config_digest(resolved), 'sha256:' + hashlib.sha256(raw).hexdigest())
            self.assertNotIn('private-image-data', json.dumps(verify.safe_inspection(resolved, data['images'][0]['reference'])))
            self.assertEqual(len(calls), 1)

    def test_saved_config_must_match_inspected_platform_user_labels_and_layers(self):
        data = manifest(True)
        actual = inspection(data, data['images'][0], True)
        actual['Descriptor'].pop('annotations')
        original = self.saved_config(actual)
        bad = []
        for field, value in [('os', 'windows'), ('architecture', 'amd64')]:
            changed = copy.deepcopy(original)
            changed[field] = value
            bad.append(changed)
        for field, value in [('User', '0'), ('Labels', {})]:
            changed = copy.deepcopy(original)
            changed['config'][field] = value
            bad.append(changed)
        changed = copy.deepcopy(original)
        changed['rootfs']['diff_ids'] = ['sha256:' + 'f' * 64]
        bad.append(changed)
        for changed in bad:
            with self.subTest(config=changed):
                execute, calls, _ = self.archive_executor(changed)
                with self.assertRaises(verify.VerificationError):
                    verify.resolve_configuration_digest(actual, data['images'][0]['reference'], data['platform'], execute)
                temporary = Path(calls[0][calls[0].index('--output') + 1])
                self.assertFalse(temporary.exists())

    def test_saved_config_rejects_linked_or_escaping_members_and_save_failures(self):
        data = manifest(True)
        actual = inspection(data, data['images'][0], True)
        actual['Descriptor'].pop('annotations')
        for options in ({'config_name': '../outside.json'}, {'linked': True}, {'failed': True}):
            with self.subTest(options=options):
                execute, calls, _ = self.archive_executor(self.saved_config(actual), **options)
                with self.assertRaises(verify.VerificationError):
                    verify.resolve_configuration_digest(actual, data['images'][0]['reference'], data['platform'], execute)
                self.assertFalse(Path(calls[0][calls[0].index('--output') + 1]).exists())

    def test_wrong_source_architecture_user_config_or_layers_are_rejected(self):
        data = manifest(True)
        original = inspection(data, data['images'][0])
        bad = []
        for field, value in [('Architecture', 'amd64'), ('Os', 'windows'), ('Id', 'sha256:' + 'f' * 64), ('Size', 0)]:
            item = copy.deepcopy(original)
            item[field] = value
            bad.append(item)
        for field, value in [('User', '0'), ('Labels', {})]:
            item = copy.deepcopy(original)
            item['Config'][field] = value
            bad.append(item)
        item = copy.deepcopy(original)
        item['RootFS']['Layers'] = []
        bad.append(item)
        item = copy.deepcopy(original)
        item['RepoDigests'] = ['another/repository@' + data['images'][0]['digest']]
        bad.append(item)
        for item in bad:
            with self.subTest(item=item), self.assertRaises(verify.VerificationError):
                verify.validate_inspection(item, data, data['images'][0])

    def test_exported_inspection_excludes_environment_and_unrelated_labels(self):
        data = manifest(True)
        actual = inspection(data, data['images'][0], True)
        actual['Config']['Labels']['unrelated-secret'] = 'private-example'
        safe = verify.safe_inspection(actual, data['images'][0].get('reference'))
        self.assertNotIn('private-example', json.dumps(safe))
        self.assertEqual(safe['RepoDigests'], [data['images'][0]['reference']])
        self.assertEqual(safe['Descriptor']['annotations']['config.digest'], data['images'][0]['configDigest'])

    def fake_process(self, data, cached=False, fail_runtime=False, unavailable=False):
        calls = []
        pulled = set()
        by_reference = {image.get('reference', image['localReference']): image for image in data['images']}
        def execute(command, **kwargs):
            calls.append(command)
            if command[:3] == ['docker', 'image', 'inspect']:
                reference = command[-1]
                if data['status'] == 'published' and reference not in pulled:
                    if unavailable:
                        return subprocess.CompletedProcess(command, 1, '', 'Cannot connect to the Docker daemon')
                    if not cached:
                        return subprocess.CompletedProcess(command, 1, '', 'Error: No such image: ' + reference)
                return subprocess.CompletedProcess(command, 0, json.dumps(inspection(data, by_reference[reference], True)), '')
            if command[:2] == ['docker', 'pull']:
                pulled.add(command[-1])
                return subprocess.CompletedProcess(command, 0, 'Downloaded by digest\n', '')
            if command[0].endswith('python3') or command[0].endswith('python'):
                runtime = Path(command[command.index('--output') + 1])
                runtime.mkdir(parents=True)
                (runtime / 'result.json').write_text(json.dumps({'status': 'failed' if fail_runtime else 'passed'}))
                return subprocess.CompletedProcess(command, 1 if fail_runtime else 0, 'runtime checks\n', '')
            raise AssertionError('Unexpected subprocess: ' + repr(command))
        return execute, calls

    def test_published_images_pull_only_six_digests_then_reuse_runtime_checks(self):
        data = manifest(True)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'release.json'
            source.write_text(json.dumps(data))
            executor, calls = self.fake_process(data)
            result = verify.execute(source, root / 'output', True, executor=executor)
            self.assertEqual(result['status'], 'passed')
            self.assertEqual(result['manifestSha256'], hashlib.sha256(source.read_bytes()).hexdigest())
            self.assertEqual(len(result['verifiedImages']), 6)
            pulls = [command for command in calls if command[:2] == ['docker', 'pull']]
            self.assertEqual(len(pulls), 6)
            self.assertTrue(all('@sha256:' in command[-1] and '--platform' in command for command in pulls))
            measurement = json.loads((root / 'output/measurements/images-distroless.json').read_text())
            self.assertTrue(all('@sha256:' in json.loads((root / 'output/measurements' / image['rawInspection']).read_text())['RepoDigests'][0] for image in measurement['images']))

    def test_cached_or_unavailable_consumer_is_rejected_before_any_pull(self):
        data = manifest(True)
        for cached, unavailable in ((True, False), (False, True)):
            with self.subTest(cached=cached), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                source = root / 'release.json'
                source.write_text(json.dumps(data))
                executor, calls = self.fake_process(data, cached=cached, unavailable=unavailable)
                with self.assertRaises(verify.VerificationError):
                    verify.execute(source, root / 'output', True, executor=executor)
                self.assertFalse(any(command[:2] == ['docker', 'pull'] for command in calls))
                self.assertEqual(json.loads((root / 'output/result.json').read_text())['status'], 'failed')

    def test_unsupported_inspect_platform_flag_falls_back_only_for_that_error(self):
        for diagnostic, expected_count in [('unknown flag: --platform\n', 2), ('Cannot connect to the Docker daemon', 1)]:
            calls = []
            def process(command, **kwargs):
                calls.append(command)
                if len(calls) == 1:
                    return subprocess.CompletedProcess(command, 1, '', diagnostic)
                return subprocess.CompletedProcess(command, 0, json.dumps({'Id': 'sha256:' + 'f' * 64}), '')
            with self.subTest(diagnostic=diagnostic), tempfile.TemporaryDirectory() as folder:
                runner = verify.Runner(Path(folder), process)
                if expected_count == 2:
                    self.assertEqual(runner.inspect('immutable-reference', 'linux/arm64')['Id'], 'sha256:' + 'f' * 64)
                    self.assertNotIn('--platform', calls[1])
                else:
                    with self.assertRaises(verify.VerificationError):
                        runner.inspect('immutable-reference', 'linux/arm64')
                self.assertEqual(len(calls), expected_count)

    def test_timeout_retains_partial_redacted_output_and_command_failure(self):
        def process(command, **kwargs):
            raise subprocess.TimeoutExpired(command, 1, output=b'partial download ghp_exampleCredential', stderr=b'network timeout')
        with tempfile.TemporaryDirectory() as folder:
            runner = verify.Runner(Path(folder), process)
            with self.assertRaises(verify.VerificationError):
                runner.run(['docker', 'pull', 'immutable-reference'], timeout=1, label='pull')
            saved = (Path(folder) / 'pull.txt').read_text()
            self.assertIn('partial download', saved)
            self.assertNotIn('ghp_exampleCredential', saved)
            command = json.loads((Path(folder) / 'commands.jsonl').read_text())
            self.assertEqual(command['exitCode'], 124)
            self.assertTrue(command['timedOut'])

    def test_changed_manifest_after_runtime_cannot_receive_a_pass(self):
        data = manifest()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'candidate.json'
            source.write_text(json.dumps(data))
            process, _ = self.fake_process(data)
            def mutate(command, **kwargs):
                completed = process(command, **kwargs)
                if command[0].endswith('python3') or command[0].endswith('python'):
                    source.write_text(source.read_text() + '\n')
                return completed
            with self.assertRaisesRegex(verify.VerificationError, 'manifest changed'):
                verify.execute(source, root / 'output', False, executor=mutate)
            self.assertEqual(json.loads((root / 'output/result.json').read_text())['status'], 'failed')

    def test_runtime_failure_preserves_failed_result(self):
        data = manifest()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'candidate.json'
            source.write_text(json.dumps(data))
            executor, _ = self.fake_process(data, fail_runtime=True)
            with self.assertRaises(verify.VerificationError):
                verify.execute(source, root / 'output', False, executor=executor)
            self.assertEqual(json.loads((root / 'output/result.json').read_text())['status'], 'failed')


if __name__ == '__main__':
    unittest.main()
