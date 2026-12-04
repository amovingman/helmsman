"""Credential ownership and output guards; no GitHub, SSH, or cluster calls."""
import base64
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('gitops_credentials', Path(__file__).resolve().parents[1] / 'scripts/connect-github-argocd.py')
credentials = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(credentials)


def public_key():
    kind = b'ssh-ed25519'
    raw = len(kind).to_bytes(4, 'big') + kind + (32).to_bytes(4, 'big') + b'x' * 32
    return 'ssh-ed25519 ' + base64.b64encode(raw).decode()


class CredentialTests(unittest.TestCase):
    def test_wrong_repository_or_missing_permissions_is_rejected(self):
        valid = {'id': 42, 'full_name': credentials.REPOSITORY, 'private': True, 'permissions': {'admin': True, 'push': True}}
        self.assertEqual(credentials.validate_repository(valid), 42)
        for change in [{'full_name': 'other/Helmsman'}, {'private': False}, {'permissions': {'push': True}}]:
            with self.assertRaises(RuntimeError):
                credentials.validate_repository({**valid, **change})

    def test_unowned_secret_is_refused_before_github_mutation(self):
        owner = {'runId': 'owner', 'engineId': 'engine', 'nodeId': 'node'}
        namespace = {'metadata': {'labels': {'helmsman.dev/local-owner': 'owner'}}}
        secret = {'metadata': {'labels': {'helmsman.dev/local-owner': 'someone-else'}}}
        with patch.object(credentials.LOCAL, 'owned_cluster', return_value=owner), patch.object(credentials, 'get', side_effect=[namespace, secret]), patch.object(credentials, 'api') as api:
            with self.assertRaisesRegex(RuntimeError, 'Secret ownership'):
                credentials.prepare()
            api.assert_not_called()

    def test_writable_matching_key_is_never_reused_or_downgraded(self):
        key = {'id': 12, 'key': public_key(), 'read_only': False}
        with patch.object(credentials, 'api', return_value=key) as api:
            with self.assertRaisesRegex(RuntimeError, 'read-only'):
                credentials.ensure_deploy_key(public_key(), 'owner', {'keyId': 12}, [key])
            api.assert_not_called()

    def test_existing_exact_read_only_key_is_reused(self):
        key = {'id': 12, 'key': public_key(), 'read_only': True}
        with patch.object(credentials, 'api') as api:
            self.assertEqual(credentials.ensure_deploy_key(public_key(), 'owner', {'keyId': 12}, [key]), key)
            api.assert_not_called()

    def test_new_key_submission_contains_only_public_key_and_read_only_scope(self):
        key = {'id': 12, 'key': public_key(), 'read_only': True}
        with patch.object(credentials, 'api', return_value=key) as api:
            credentials.ensure_deploy_key(public_key(), 'owner', {}, [])
        self.assertEqual(api.call_args.kwargs['body'], {'title': 'helmsman-argocd-owner', 'key': public_key(), 'read_only': True})
        self.assertNotIn('PRIVATE', str(api.call_args))

    def test_known_hosts_keeps_other_hosts_and_replaces_only_target_entries(self):
        before = 'example.com ssh-rsa old\n[ssh.github.com]:443,retained.example ssh-rsa stale\n'
        result = credentials.merge_known_hosts(before, [public_key()])
        self.assertIn('example.com ssh-rsa old\n', result)
        self.assertIn('retained.example ssh-rsa stale\n', result)
        self.assertIn('[ssh.github.com]:443 ' + public_key() + '\n', result)
        self.assertNotIn('[ssh.github.com]:443,', result)
        for invalid in ['ssh-dss AAAA', 'ssh-ed25519 AAAA', public_key() + '\nmalicious']:
            with self.assertRaises(RuntimeError):
                credentials.merge_known_hosts(before, [invalid])

    def test_openssh_derived_public_comment_is_removed_before_registration(self):
        with tempfile.TemporaryDirectory() as temporary:
            key = Path(temporary) / 'key'
            key.write_text('local private key fixture')
            key.chmod(0o600)
            record = {}
            with patch.object(credentials, 'KEY', key), patch.object(credentials.LOCAL, 'run', return_value=public_key() + ' helmsman-argocd\n'), patch.object(credentials.LOCAL, 'write_json'):
                self.assertEqual(credentials.prepare_key(record), public_key())
            self.assertEqual(record['publicFingerprint'], credentials.fingerprint(public_key()))

    def test_key_record_cannot_adopt_an_unrecorded_private_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            key = state / 'github-deploy-key'
            key.write_text('do not read this unrelated key')
            key.chmod(0o600)
            with patch.object(credentials, 'STATE', state), patch.object(credentials, 'KEY', key), patch.object(credentials, 'RECORD', state / 'github-deploy-key.json'), patch.object(credentials.LOCAL, 'run') as run:
                with self.assertRaisesRegex(RuntimeError, 'ownership record'):
                    credentials.load_record({'runId': 'owner', 'engineId': 'engine', 'nodeId': 'node'})
                run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
