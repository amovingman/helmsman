"""Published release/rollback observation guards; no cluster mutations."""
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from release_fixture import write_release_pair

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('release_verification', ROOT / 'scripts/verify-release.py')
VERIFY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFY)


class ReleaseVerificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.repo = Path(folder.name).resolve()
        stages = write_release_pair(cls.repo, VERIFY.DEPLOY.UPDATE)
        cls.fixture_source, cls.fixture_revision = stages['released']

    def setUp(self):
        self.revision = 'a' * 40
        self.images = {}
        self.apps, self.deployments, self.pods = [], [], []
        for name in VERIFY.OBSERVE.APP_NAMES:
            self.apps.append({'metadata': {'name': name}, 'spec': {
                'source': {'repoURL': VERIFY.BOOT.GITHUB_REPO, 'targetRevision': 'main'},
                'syncPolicy': {'automated': {'enabled': True, 'prune': True, 'selfHeal': True}}},
                'status': {'sync': {'status': 'Synced', 'revision': self.revision},
                           'health': {'status': 'Healthy'}}})
        for name in VERIFY.OBSERVE.SERVICES:
            image = {'service': name, 'reference': 'ghcr.io/amovingman/helmsman-' + name + '@sha256:' + 'b' * 64,
                     'digest': 'sha256:' + 'b' * 64, 'configDigest': 'sha256:' + 'c' * 64,
                     'sourceGitSha': 'd' * 40}
            self.images[name] = image
            self.deployments.append({'metadata': {'name': name, 'namespace': 'helmsman', 'uid': name + '-uid', 'generation': 2},
                'spec': {'replicas': 1, 'template': {'spec': {'containers': [{'name': name, 'image': image['reference']}]}}},
                'status': {'observedGeneration': 2, 'replicas': 1, 'updatedReplicas': 1, 'availableReplicas': 1, 'readyReplicas': 1}})
            self.pods.append({'metadata': {'name': name + '-pod', 'namespace': 'helmsman',
                'labels': {'app.kubernetes.io/name': name}},
                'spec': {'containers': [{'name': name, 'image': image['reference']}]},
                'status': {'phase': 'Running', 'conditions': [{'type': 'Ready', 'status': 'True'}],
                           'containerStatuses': [{'name': name, 'ready': True, 'imageID': 'containerd://' + image['configDigest']}]}})

    def validate(self):
        return VERIFY.validate_snapshot(self.apps, self.deployments, self.pods, self.images,
                                        self.revision, VERIFY.BOOT.GITHUB_REPO)

    def test_all_six_running_identities_and_seven_apps_pass(self):
        self.assertEqual(len(self.validate()), 6)

    def test_stale_or_unhealthy_child_fails_even_with_healthy_root(self):
        self.apps[-1]['status']['sync']['revision'] = 'd' * 40
        with self.assertRaises(RuntimeError):
            self.validate()

    def test_old_pod_or_wrong_runtime_id_fails(self):
        for target, key, value in [(self.pods[0]['spec']['containers'][0], 'image', 'old:tag'),
                                   (self.pods[0]['status']['containerStatuses'][0], 'imageID', 'sha256:' + 'e' * 64)]:
            old = target[key]
            target[key] = value
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                self.validate()
            target[key] = old

    def test_rollout_must_finish_including_surge_and_termination(self):
        original = copy.deepcopy(self.deployments)
        for key, value in [('replicas', 2), ('updatedReplicas', 0), ('observedGeneration', 1)]:
            self.deployments = copy.deepcopy(original)
            self.deployments[0]['status'][key] = value
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                self.validate()
        self.deployments = original
        self.pods[0]['metadata']['deletionTimestamp'] = '2026-11-26T14:00:00Z'
        with self.assertRaises(RuntimeError):
            self.validate()

    def test_missing_duplicate_and_extra_app_deployments_fail(self):
        original = copy.deepcopy(self.deployments)
        for replacement in [original[:-1], original + [original[0]],
                            original + [{'metadata': {'name': 'unrelated'}}]]:
            self.deployments = replacement
            with self.assertRaises(RuntimeError):
                self.validate()

    def test_pod_readiness_and_service_membership_are_required(self):
        for change in [lambda: self.pods.pop(),
                       lambda: self.pods[0]['status'].update(phase='Pending'),
                       lambda: self.pods[0]['status']['conditions'][0].update(status='False'),
                       lambda: self.pods[0]['spec']['containers'].append({'name': 'sidecar', 'image': 'x'}),
                       lambda: self.pods[0]['status']['containerStatuses'].append({'name': 'sidecar', 'ready': True})]:
            original = copy.deepcopy(self.pods)
            change()
            with self.assertRaises(RuntimeError):
                self.validate()
            self.pods = original

    def test_actual_committed_receipts_are_read_from_requested_git_sha(self):
        revision = self.fixture_revision
        images = VERIFY.expected_images(self.repo, revision, 'amd64')
        self.assertEqual(set(images), set(VERIFY.OBSERVE.SERVICES))
        self.assertTrue(all(image['sourceGitSha'] == self.fixture_source for image in images.values()))

    def test_receipt_mismatch_is_refused_and_extra_fields_are_never_exported(self):
        revision = self.fixture_revision
        actual_run = subprocess.run
        def altered_run(command, **kwargs):
            result = actual_run(command, **kwargs)
            if 'release-amd64.json' in command[-1] and result.returncode == 0:
                receipt = json.loads(result.stdout)
                receipt['unexpectedCredential'] = 'sentinel-private-value'
                result.stdout = json.dumps(receipt)
            return result
        with patch.object(VERIFY.subprocess, 'run', side_effect=altered_run):
            images = VERIFY.expected_images(self.repo, revision, 'amd64')
            self.assertNotIn('sentinel-private-value', json.dumps(images))
        def mismatched_run(command, **kwargs):
            result = altered_run(command, **kwargs)
            if 'release-amd64.json' in command[-1] and result.returncode == 0:
                receipt = json.loads(result.stdout)
                receipt['reference'] = 'ghcr.io/amovingman/helmsman-gateway@sha256:' + 'f' * 64
                result.stdout = json.dumps(receipt)
            return result
        with patch.object(VERIFY.subprocess, 'run', side_effect=mismatched_run), self.assertRaises(RuntimeError):
            VERIFY.expected_images(self.repo, revision, 'amd64')

    def test_evidence_excludes_secrets_even_on_a_bad_live_source(self):
        self.apps[0]['spec']['source']['repoURL'] = 'ssh://user:sentinel-private-value@example.com/repo'
        self.apps[0]['status']['health']['message'] = 'sentinel-private-value'
        self.deployments[0]['spec']['template']['spec']['containers'][0]['env'] = [{'name': 'KEY', 'value': 'sentinel-private-value'}]
        with tempfile.TemporaryDirectory() as folder:
            runner = VERIFY.OBSERVE.Runner(Path(folder))
            def get(resource, **kwargs):
                return {'items': {'applications.argoproj.io': self.apps, 'deployments': self.deployments, 'pods': self.pods}[resource]}
            with patch.object(runner, 'get', side_effect=get):
                VERIFY.observe(runner, Path(folder), VERIFY.BOOT.GITHUB_REPO)
            evidence = (Path(folder) / 'observations.jsonl').read_text()
            self.assertNotIn('sentinel-private-value', evidence)
            self.assertFalse(json.loads(evidence)['applications'][0]['sourceMatchesExpected'])

    def test_invalid_cli_revision_preserves_failure_and_existing_output(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'run'
            command = ['python3', str(ROOT / 'scripts/verify-release.py'), '--revision', 'main', '--output', str(output)]
            first = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(first.returncode, 0)
            result = json.loads((output / 'result.json').read_text())
            self.assertEqual(result['status'], 'failed')
            before = (output / 'result.json').read_bytes()
            second = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(second.returncode, 0)
            self.assertEqual((output / 'result.json').read_bytes(), before)

    def run_main(self, folder, *, stale=False, profile='published', pending=False):
        folder = Path(folder)
        state, local, output = folder / 'gitops', folder / 'local', folder / 'output'
        state.mkdir()
        local.mkdir()
        revision = self.fixture_revision
        images = VERIFY.expected_images(self.repo, revision, 'amd64')
        for app in self.apps:
            app['status']['sync']['revision'] = 'f' * 40 if stale else revision
        for deployment, pod in zip(self.deployments, self.pods):
            name = deployment['metadata']['name']
            deployment['spec']['template']['spec']['containers'][0]['image'] = images[name]['reference']
            pod['spec']['containers'][0]['image'] = images[name]['reference']
            pod['status']['containerStatuses'][0]['imageID'] = images[name]['configDigest']
        owner = {'runId': 'test-owner', 'nodeId': 'test-node', 'creationPending': pending}
        (local / 'owner.json').write_text(json.dumps(owner))
        (state / 'active.json').write_text(json.dumps({'repoURL': VERIFY.BOOT.GITHUB_REPO,
            'imageMode': profile, 'imageArchitecture': 'amd64', 'targetRevision': 'main',
            'ownerRunId': owner['runId'], 'nodeId': owner['nodeId']}))
        kubeconfig = folder / 'kubeconfig'
        kubeconfig.write_text('synthetic private kubeconfig')
        kubeconfig.chmod(0o600)
        calls = []
        def get(resource, *args, **kwargs):
            calls.append(resource)
            if resource == 'namespace':
                return {'metadata': {'labels': {'helmsman.dev/local-owner': owner['runId']}}}
            return {'items': {'applications.argoproj.io': self.apps, 'deployments': self.deployments, 'pods': self.pods}[resource]}
        argv = ['verify-release.py', '--revision', revision, '--output', str(output), '--timeout', '1']
        with patch.object(sys, 'argv', argv), patch.object(sys, 'stdout', new_callable=io.StringIO), patch.dict(os.environ), \
             patch.object(VERIFY, 'ROOT', self.repo), \
             patch.object(VERIFY.BOOT, 'STATE', state), \
             patch.object(VERIFY.BOOT.LOCAL, 'STATE', local), \
             patch.object(VERIFY.BOOT.LOCAL, 'KUBECONFIG', kubeconfig), \
             patch.object(VERIFY.BOOT.LOCAL, 'owned_cluster', return_value=owner) as owned, \
             patch.object(VERIFY.BOOT, 'native_architecture', return_value='amd64'), \
             patch.object(VERIFY.OBSERVE.Runner, 'get', side_effect=get), \
             patch.object(VERIFY.time, 'monotonic', side_effect=[0, 2]):
            if stale or profile != 'published' or pending:
                with self.assertRaises(RuntimeError):
                    VERIFY.main()
            else:
                VERIFY.main()
            if profile != 'published' or pending:
                owned.assert_not_called()
        return output, calls

    def test_command_success_records_exact_revision_and_whitelisted_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            output, calls = self.run_main(folder)
            result = json.loads((output / 'result.json').read_text())
            self.assertEqual(result['status'], 'passed')
            self.assertEqual(result['deployments'], 6)
            self.assertEqual(len(result['images']), 6)
            self.assertEqual(calls, ['namespace', 'applications.argoproj.io', 'deployments', 'pods'])
            self.assertIn('not rollback', result['scope'])

    def test_command_timeout_keeps_failed_observation(self):
        with tempfile.TemporaryDirectory() as folder:
            output, _ = self.run_main(folder, stale=True)
            result = json.loads((output / 'result.json').read_text())
            self.assertEqual(result['status'], 'failed')
            self.assertIn('timed out', result['error'])
            self.assertTrue((output / 'observations.jsonl').is_file())

    def test_command_refuses_local_profile_and_pending_creation_without_cluster_calls(self):
        for options in [{'profile': 'local'}, {'pending': True}]:
            with self.subTest(options=options), tempfile.TemporaryDirectory() as folder:
                output, calls = self.run_main(folder, **options)
                self.assertEqual(calls, [])
                self.assertEqual(json.loads((output / 'result.json').read_text())['status'], 'failed')


if __name__ == '__main__':
    unittest.main()
