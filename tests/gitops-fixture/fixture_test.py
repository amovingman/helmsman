"""Focused safety checks; no Docker engine or Kubernetes calls."""
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('gitops_fixture', Path(__file__).resolve().parents[2] / 'scripts/gitops-fixture.py')
fixture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fixture)


class FixtureSafetyTest(unittest.TestCase):
    def test_ownership_refuses_foreign_and_recreated_resources(self):
        state = {'fixtureId': 'a' * 32, 'ownerRunId': 'owner'}
        labels = fixture.labels(state)
        fixture.require_labels({'Labels': labels}, state)
        for foreign in [{}, {'Labels': {**labels, 'helmsman.dev/git-fixture': 'other'}}]:
            with self.assertRaisesRegex(RuntimeError, 'ownership'):
                fixture.require_labels(foreign, state)

    def test_tar_is_owned_by_runtime_user_and_contains_only_the_bare_repo(self):
        with tempfile.TemporaryDirectory() as temporary:
            bare = Path(temporary) / 'helmsman.git'
            bare.mkdir()
            (bare / 'HEAD').write_text('ref: refs/heads/main\n')
            payload = fixture.repository_tar(bare)
            with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
                members = archive.getmembers()
                self.assertEqual({member.name for member in members}, {'helmsman.git', 'helmsman.git/HEAD'})
                self.assertTrue(all(member.uid == member.gid == 65532 for member in members))
            (bare / 'escape').symlink_to('/etc/passwd')
            with self.assertRaisesRegex(RuntimeError, 'link'):
                fixture.repository_tar(bare)

    def test_endpoint_service_is_selectorless_and_owned(self):
        state = {'fixtureId': 'a' * 32, 'ownerRunId': 'owner'}
        objects = fixture.service_objects(state, '172.18.0.3')
        self.assertNotIn('selector', objects[0]['spec'])
        self.assertEqual(objects[1]['endpoints'][0]['addresses'], ['172.18.0.3'])
        self.assertEqual(objects[1]['metadata']['labels']['kubernetes.io/service-name'], 'helmsman-git')
        self.assertTrue(all(item['metadata']['labels']['helmsman.dev/git-fixture'] == state['fixtureId'] for item in objects))
        for bad in ['127.0.0.1', '0.0.0.0', 'not-an-IP']:
            with self.assertRaises((RuntimeError, ValueError)):
                fixture.service_objects(state, bad)

    def test_stop_verifies_every_resource_before_any_delete(self):
        state = {'fixtureId': 'a' * 32, 'ownerRunId': 'owner', 'engineId': 'engine', 'nodeId': 'node', 'containerName': 'container', 'volumeName': 'volume'}
        with patch.object(fixture, 'verify_owner'), patch.object(fixture, 'resource_snapshot', side_effect=RuntimeError('ownership mismatch')), patch.object(fixture.local, 'run') as run, patch.object(fixture.local, 'kube') as kube:
            with self.assertRaisesRegex(RuntimeError, 'ownership'):
                fixture.cleanup(state)
        run.assert_not_called()
        kube.assert_not_called()

    def test_linked_worktree_is_rejected_before_origin_or_engine_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            source = state / 'source'
            source.mkdir()
            (source / '.git').write_text('gitdir: ../actual/.git/worktrees/source\n')
            with patch.object(fixture, 'STATE', state), patch.object(fixture.local, 'run') as run:
                with self.assertRaisesRegex(RuntimeError, 'private Git metadata'):
                    fixture.validate_source(source)
                run.assert_not_called()

    def test_source_rejects_shared_common_git_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            source = state / 'source'
            private_git = source / '.git'
            private_git.mkdir(parents=True)
            with patch.object(fixture, 'STATE', state), patch.object(fixture.local, 'run', side_effect=[str(private_git), str(state / 'outside.git')]):
                with self.assertRaisesRegex(RuntimeError, 'private Git metadata'):
                    fixture.validate_source(source)
            replies = [str(private_git), str(private_git), str(source), 'main', '', 'a' * 40]
            with patch.object(fixture, 'STATE', state), patch.object(fixture.local, 'run', side_effect=replies):
                self.assertEqual(fixture.validate_source(source), source.resolve())

    def test_source_cannot_be_the_actual_repository(self):
        with self.assertRaisesRegex(RuntimeError, 'ignored snapshot'):
            fixture.validate_source(fixture.ROOT)


if __name__ == '__main__':
    unittest.main()
