"""Guards for binding a fresh deployment to the verified updater commit."""
import copy
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location('reference_deployment', ROOT / 'scripts/check-reference-deployment.py')
CHECK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK)


class ReferenceDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.release = {'platform': 'linux/amd64', 'repositoryPrefix': 'ghcr.io/amovingman/helmsman',
                        'source': {'gitSha': 'a' * 40, 'fingerprint': 'b' * 64},
                        'images': [{'service': name, 'reference': 'ghcr.io/amovingman/helmsman-' + name + '@sha256:' + 'c' * 64}
                                   for name in CHECK.UPDATE.SERVICES]}
        self.result = {'status': 'passed', 'finalGitSha': 'd' * 40, 'sourceGitSha': 'a' * 40,
                       'sourceFingerprint': 'b' * 64, 'services': list(CHECK.UPDATE.SERVICES)}
        self.environment = {'GITHUB_ACTIONS': 'true', 'GITHUB_REPOSITORY': 'amovingman/Helmsman',
                            'GITHUB_REF': 'refs/heads/main', 'GITHUB_EVENT_NAME': 'push',
                            'GHCR_TOKEN': 'synthetic-test-token', 'GHCR_USERNAME': 'github-actions[bot]'}
        self.deployments = []
        for image in self.release['images']:
            self.deployments.append({'metadata': {'name': image['service'], 'generation': 1},
                                     'spec': {'replicas': 1, 'template': {'spec': {
                                         'containers': [{'name': image['service'], 'image': image['reference']}],
                                         'imagePullSecrets': [{'name': CHECK.SECRET_NAME}]}}},
                                     'status': {'observedGeneration': 1, 'updatedReplicas': 1,
                                                'availableReplicas': 1, 'readyReplicas': 1}})

    def context(self):
        CHECK.validate_context(self.release, self.result, self.environment, 'd' * 40)

    def test_exact_trusted_result_and_noop_are_accepted(self):
        self.context()
        self.result['status'] = 'noop'
        self.context()

    def test_wrong_checkout_source_or_missing_service_refused(self):
        original = copy.deepcopy(self.result)
        for key, value in [('finalGitSha', 'f' * 40), ('sourceGitSha', 'f' * 40),
                           ('sourceFingerprint', 'f' * 64), ('services', ['gateway']), ('status', 'failed')]:
            self.result = dict(original, **{key: value})
            with self.subTest(key=key), self.assertRaises(CHECK.UPDATE.UpdateError):
                self.context()

    def test_untrusted_events_and_missing_token_refused(self):
        original = dict(self.environment)
        for key, value in [('GITHUB_EVENT_NAME', 'pull_request'), ('GITHUB_REPOSITORY', 'fork/Helmsman'),
                           ('GITHUB_REF', 'refs/heads/topic'), ('GHCR_TOKEN', ''), ('GHCR_USERNAME', 'bad\nname')]:
            self.environment = dict(original, **{key: value})
            with self.subTest(key=key), self.assertRaises(CHECK.UPDATE.UpdateError):
                self.context()

    def test_wrong_architecture_or_registry_refused(self):
        self.release['platform'] = 'linux/arm64'
        with self.assertRaises(CHECK.UPDATE.UpdateError):
            self.context()
        self.release.update(platform='linux/amd64', repositoryPrefix='ghcr.io/foreign/helmsman')
        with self.assertRaises(CHECK.UPDATE.UpdateError):
            self.context()

    def test_all_six_ready_canonical_references(self):
        CHECK.validate_deployments(self.deployments, self.release)

    def test_runtime_config_or_manifest_identity_is_bound_to_publication(self):
        image = {'configDigest': 'sha256:' + 'a' * 64, 'digest': 'sha256:' + 'b' * 64,
                 'reference': 'ghcr.io/amovingman/helmsman-auth@sha256:' + 'b' * 64}
        for value in (image['configDigest'], image['digest'], image['reference'],
                      'containerd://' + image['configDigest'], 'docker-pullable://' + image['reference']):
            self.assertTrue(CHECK.pod_image_matches(value, image))
        for value in (None, '', 'sha256:' + 'c' * 64, 'other.invalid/auth@' + image['digest']):
            self.assertFalse(CHECK.pod_image_matches(value, image))

    def test_wrong_digest_readiness_secret_and_duplicate_services_refused(self):
        original = copy.deepcopy(self.deployments)
        for change in ('image', 'readiness', 'secret', 'duplicate', 'sidecar'):
            deployments = copy.deepcopy(original)
            pod = deployments[0]['spec']['template']['spec']
            if change == 'image':
                pod['containers'][0]['image'] = 'unverified:mutable'
            elif change == 'readiness':
                deployments[0]['status']['readyReplicas'] = 0
            elif change == 'secret':
                pod['imagePullSecrets'] = []
            elif change == 'duplicate':
                deployments[-1] = deployments[0]
            else:
                pod['containers'].append({'name': 'extra', 'image': 'unverified'})
            with self.subTest(change=change), self.assertRaises(CHECK.UPDATE.UpdateError):
                CHECK.validate_deployments(deployments, self.release)


if __name__ == '__main__':
    unittest.main()
