"""Local bootstrap ownership/build guards use mocked commands; no engine is contacted."""
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location('local_cluster', Path(__file__).resolve().parents[1] / 'scripts/local-cluster.py')
cluster = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cluster)
RUN_COMMAND = cluster.run


class LocalClusterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        self.logs = self.root / 'logs'
        self.logs.mkdir()
        for name, value in [('go.mod', 'module fixture\ngo 1.27.4\n'), ('.dockerignore', '**\n!go.mod\n'), ('containers/base-images.json', '{}\n')]:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value)
        for service in cluster.SERVICES:
            folder = self.root / 'services' / service
            folder.mkdir(parents=True)
            (folder / 'main.go').write_text('package main\nfunc main() {}\n')
            (folder / 'Dockerfile').write_text('FROM fixture\n')
        self.revision = 'a' * 40
        self.engine = 'fixture-engine'
        self.node_id = 'b' * 64
        self.exists = True
        self.node = {'Id': self.node_id, 'Name': '/helmsman-control-plane', 'Created': (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(), 'Config': {'Labels': {'io.x-k8s.kind.cluster': 'helmsman'}}}
        self.owner = {'name': 'helmsman', 'runId': 'fixture-owner', 'engineId': self.engine, 'nodeId': self.node_id, 'createdAt': datetime.now(timezone.utc).isoformat()}
        (self.state / 'owner.json').write_text(json.dumps(self.owner))
        self.commands = []
        self.after_build = None
        self.create_failure = None
        self.after_create = None
        for name, value in [('ROOT', self.root), ('STATE', self.state), ('KUBECONFIG', self.root / 'kubeconfig')]:
            patcher = patch.object(cluster, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(cluster, 'run', side_effect=self.fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.print_patch = patch('builtins.print')
        self.print_patch.start()
        self.addCleanup(self.print_patch.stop)

    def fake_run(self, command, **kwargs):
        self.commands.append(command)
        if command[:3] == ['kind', 'get', 'clusters']:
            return 'helmsman\n' if self.exists else ''
        if command[:3] == ['kind', 'create', 'cluster']:
            self.exists = True
            if self.after_create:
                self.after_create()
            if self.create_failure:
                raise self.create_failure
            cluster.KUBECONFIG.write_text('fixture config\n')
            return ''
        if command[:3] == ['kind', 'export', 'kubeconfig']:
            cluster.KUBECONFIG.write_text('fixture config\n')
            return ''
        if command[:3] == ['kind', 'delete', 'cluster']:
            self.exists = False
            return ''
        if command[:3] == ['kind', 'load', 'docker-image']:
            return ''
        if command[:3] == ['docker', 'info', '--format']:
            return self.engine if command[-1] == '{{.ID}}' else 'arm64'
        if command[:2] == ['docker', 'inspect']:
            return json.dumps(self.node) if '{{json .}}' in command else self.node['Id']
        if command[:3] == ['docker', 'buildx', 'build']:
            if self.after_build:
                self.after_build(command)
            return ''
        if command[:3] == ['docker', 'image', 'inspect']:
            return json.dumps([{'Id': 'sha256:' + 'c' * 64, 'Os': 'linux', 'Architecture': 'arm64'}])
        if command == ['git', 'rev-parse', 'HEAD']:
            return self.revision
        if command == ['git', 'status', '--porcelain']:
            return ''
        raise AssertionError('Unexpected command: ' + repr(command))

    def test_mutating_operation_lock_rejects_concurrent_holder_and_releases(self):
        with cluster.operation_lock():
            with self.assertRaisesRegex(RuntimeError, 'operation'):
                with cluster.operation_lock():
                    self.fail('concurrent operation acquired the lock')
        with cluster.operation_lock():
            pass

    def test_cli_cannot_execute_mutation_while_another_operation_holds_lock(self):
        with cluster.operation_lock(), patch('sys.argv', ['local-cluster.py', 'up']), patch.dict(os.environ), patch.object(cluster, 'execute') as execute:
            with self.assertRaisesRegex(RuntimeError, 'operation'):
                cluster.main()
        execute.assert_not_called()

    def test_build_tag_tracks_relative_production_and_container_inputs(self):
        first = cluster.build_images(self.logs)
        files = first['buildInputs']['files']
        self.assertTrue(all(not Path(name).is_absolute() for name in files))
        for name in ['go.mod', '.dockerignore', 'containers/base-images.json', 'services/auth/main.go', 'services/gateway/Dockerfile']:
            with self.subTest(name=name):
                path = self.root / name
                before = path.read_text()
                path.write_text(before + '\n')
                changed = cluster.build_images(self.logs)
                self.assertNotEqual(first['tag'], changed['tag'])
                path.write_text(before)
        (self.root / 'go.sum').write_text('fixture sum\n')
        self.assertNotEqual(first['tag'], cluster.build_images(self.logs)['tag'])
        (self.root / 'go.sum').unlink()
        (self.root / 'services/auth/main_test.go').write_text('package main\n')
        self.assertEqual(first['tag'], cluster.build_images(self.logs)['tag'])

    def test_last_build_input_or_head_change_refuses_load_and_deploy_manifest(self):
        for name in ['services/auth/main.go', 'services/gateway/Dockerfile', '.dockerignore', 'HEAD']:
            with self.subTest(name=name):
                self.commands.clear()
                self.revision = 'a' * 40
                def mutate(command):
                    if 'services/gateway/Dockerfile' in command:
                        if name == 'HEAD':
                            self.revision = 'd' * 40
                        else:
                            path = self.root / name
                            path.write_text(path.read_text() + '\n')
                self.after_build = mutate
                with self.assertRaisesRegex(RuntimeError, 'inputs changed'):
                    cluster.build_images(self.logs)
                self.assertFalse(any(command[:3] == ['kind', 'load', 'docker-image'] for command in self.commands))
                self.assertFalse((self.state / 'images.json').exists())

    def test_stale_image_inputs_refuse_deployment_before_namespace_mutation(self):
        images = cluster.build_images(self.logs)
        path = self.root / 'services/auth/main.go'
        path.write_text(path.read_text() + '\n')
        with patch.object(cluster, 'kube') as kube:
            with self.assertRaisesRegex(RuntimeError, 'inputs changed'):
                cluster.deploy(self.logs, images)
        kube.assert_not_called()

    def test_unrelated_namespace_is_rejected_before_any_apply(self):
        images = cluster.build_images(self.logs)
        current = json.dumps({'metadata': {'labels': {'helmsman.dev/local-owner': 'somebody-else'}}})
        with patch.object(cluster, 'kube', return_value=current) as kube:
            with self.assertRaisesRegex(RuntimeError, 'namespace ownership'):
                cluster.deploy(self.logs, images)
        self.assertEqual(kube.call_count, 1)
        self.assertEqual(kube.call_args.args[:3], ('get', 'namespace', 'helmsman'))

    def test_argo_tracked_workloads_refuse_imperative_deploy_before_secret_or_helm(self):
        images = cluster.build_images(self.logs)
        namespace = json.dumps({'metadata': {'labels': {'helmsman.dev/local-owner': self.owner['runId']}}})
        tracked = json.dumps({'items': [{'metadata': {'annotations': {'argocd.argoproj.io/tracking-id': 'helmsman-gateway:apps/Deployment:helmsman/gateway'}}}]})
        self.commands.clear()
        with patch.object(cluster, 'kube', side_effect=[namespace, tracked]) as kube:
            with self.assertRaisesRegex(RuntimeError, 'ArgoCD owns'):
                cluster.deploy(self.logs, images)
        self.assertEqual([call.args[0] for call in kube.call_args_list], ['get', 'get'])
        self.assertFalse(any(command[0] == 'helm' for command in self.commands))
        self.assertFalse((self.state / 'credentials.json').exists())

    def test_down_refuses_before_kind_delete_while_git_fixture_exists(self):
        fixture = self.root / '.cache/helmsman-gitops/fixture.json'
        fixture.parent.mkdir(parents=True)
        fixture.write_text('{}')
        self.commands.clear()
        with self.assertRaisesRegex(RuntimeError, 'Stop the owned Git fixture'):
            cluster.execute('down', self.logs)
        self.assertFalse(any(command[:3] == ['kind', 'delete', 'cluster'] for command in self.commands))
        self.assertTrue((self.state / 'owner.json').exists())

    def test_interrupted_creation_records_verified_node_and_allows_down(self):
        (self.state / 'owner.json').unlink()
        self.exists = False
        self.create_failure = RuntimeError('fixture interrupted create')
        with self.assertRaisesRegex(RuntimeError, 'interrupted create'):
            cluster.create(self.logs)
        owner = json.loads((self.state / 'owner.json').read_text())
        self.assertEqual(owner['nodeId'], self.node_id)
        self.assertEqual(cluster.owned_cluster()['nodeId'], self.node_id)
        with patch('sys.argv', ['local-cluster.py', 'down']), patch.dict(os.environ):
            cluster.main()
        self.assertFalse((self.state / 'owner.json').exists())
        self.assertFalse(self.exists)

    def test_failed_creation_does_not_record_unrelated_node_or_mask_original_error(self):
        (self.state / 'owner.json').unlink()
        self.exists = False
        self.create_failure = RuntimeError('fixture interrupted create')
        self.node['Config']['Labels'] = {'io.x-k8s.kind.cluster': 'unrelated'}
        with self.assertRaisesRegex(RuntimeError, 'fixture interrupted create'):
            cluster.create(self.logs)
        self.assertNotIn('nodeId', json.loads((self.state / 'owner.json').read_text()))

    def test_pending_creation_cannot_adopt_old_unlabeled_or_other_engine_node(self):
        for problem in ['old node', 'wrong cluster label', 'wrong name', 'wrong engine', 'invalid node ID']:
            with self.subTest(problem=problem):
                original = json.loads(json.dumps(self.node))
                owner = dict(self.owner)
                owner.pop('nodeId')
                (self.state / 'owner.json').write_text(json.dumps(owner))
                if problem == 'old node':
                    self.node['Created'] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
                elif problem == 'wrong cluster label':
                    self.node['Config']['Labels'] = {'io.x-k8s.kind.cluster': 'another-cluster'}
                elif problem == 'wrong name':
                    self.node['Name'] = '/unrelated-control-plane'
                elif problem == 'invalid node ID':
                    self.node['Id'] = 'invalid'
                else:
                    self.engine = 'other-engine'
                with self.assertRaises(RuntimeError):
                    cluster.owned_cluster()
                self.assertNotIn('nodeId', json.loads((self.state / 'owner.json').read_text()))
                self.node = original
                self.engine = self.owner['engineId']

    def test_verified_existing_node_identity_cannot_be_replaced(self):
        self.node['Id'] = 'e' * 64
        with self.assertRaisesRegex(RuntimeError, 'node differs'):
            cluster.owned_cluster()

    def test_actual_docker_nanoseconds_can_complete_only_the_pending_owned_creation(self):
        for pending in ['2026-11-27T18:08:47.639310+00:00','2026-11-27T18:08:47.639310382Z']:
            with self.subTest(pending=pending):
                owner=dict(self.owner,createdAt=pending,creationPending=True);owner.pop('nodeId')
                (self.state/'owner.json').write_text(json.dumps(owner))
                self.node['Created']='2026-11-27T18:08:47.930123382+00:00'
                result=cluster.owned_cluster()
                self.assertEqual(result['nodeId'],self.node_id)
                self.assertFalse(result['creationPending'])
                self.assertEqual(result['createdAt'],owner['createdAt'])

    def test_rfc3339_fraction_precision_z_and_offsets_are_normalized_without_rounding(self):
        cases=[('2026-11-27T18:08:47Z',0),('2026-11-27T18:08:47.930Z',930000),
               ('2026-11-27T18:08:47.930123+00:00',930123),
               ('2026-11-27T18:08:47.930123999Z',930123),
               ('2026-11-27T20:08:47.930123382+02:00',930123)]
        for value,microseconds in cases:
            with self.subTest(value=value):
                parsed=cluster.rfc3339_timestamp(value)
                self.assertEqual(parsed.astimezone(timezone.utc),datetime(2026,11,27,18,8,47,microseconds,tzinfo=timezone.utc))
                self.assertIsNotNone(parsed.tzinfo)

    def test_naive_or_malformed_docker_and_pending_timestamps_never_adopt_a_node(self):
        invalid=['2026-11-27T18:08:47.930123', '2026-11-27 18:08:47Z',
                 '2026-11-27T18:08:47.Z','2026-11-27T18:08:47.1234567890Z',
                 '2026-11-27T18:08:47+00:60','2026-11-27T18:08:47+24:00',
                 '2026-02-30T18:08:47Z','not-a-timestamp',None,True]
        for field in ['Created','createdAt']:
            for value in invalid:
                with self.subTest(field=field,value=value):
                    owner=dict(self.owner,createdAt='2026-11-27T18:08:47.639310Z',creationPending=True);owner.pop('nodeId')
                    self.node['Created']='2026-11-27T18:08:47.930123382Z'
                    if field=='Created':self.node[field]=value
                    else:owner[field]=value
                    (self.state/'owner.json').write_text(json.dumps(owner))
                    with self.assertRaises(RuntimeError):cluster.owned_cluster()
                    self.assertEqual(json.loads((self.state/'owner.json').read_text()),owner)

    def test_nanosecond_creation_before_pending_time_is_rejected_across_offsets(self):
        for value in ['2026-11-27T18:08:47.639309999Z','2026-11-27T19:08:47.639309999+01:00']:
            with self.subTest(value=value):
                owner=dict(self.owner,createdAt='2026-11-27T18:08:47.639310+00:00',creationPending=True);owner.pop('nodeId')
                (self.state/'owner.json').write_text(json.dumps(owner));self.node['Created']=value
                with self.assertRaises(RuntimeError):cluster.owned_cluster()
                self.assertEqual(json.loads((self.state/'owner.json').read_text()),owner)

    def test_truncation_cannot_adopt_a_node_older_within_the_same_microsecond(self):
        owner=dict(self.owner,createdAt='2026-11-27T18:08:47.639310900Z',creationPending=True);owner.pop('nodeId')
        (self.state/'owner.json').write_text(json.dumps(owner));self.node['Created']='2026-11-27T18:08:47.639310100Z'
        with self.assertRaises(RuntimeError):cluster.owned_cluster()
        self.assertEqual(json.loads((self.state/'owner.json').read_text()),owner)

    def test_timeout_preserves_bounded_output_without_private_command_data(self):
        # Exercise the real run wrapper, while replacing its subprocess call.
        with patch.object(cluster, 'ROOT', self.root):
            failure = subprocess.TimeoutExpired(['kind', 'create'], 1, output='x' * 100000, stderr=b'fixture timeout detail')
            log = self.logs / 'timeout.txt'
            with patch.object(cluster.subprocess, 'run', side_effect=failure):
                with self.assertRaisesRegex(RuntimeError, 'timed out'):
                    RUN_COMMAND(['kind', 'create'], timeout=1, log=log)
            self.assertIn('fixture timeout detail', log.read_text())
            self.assertLess(log.stat().st_size, 70000)
            with patch.object(cluster.subprocess, 'run', side_effect=subprocess.TimeoutExpired(['kubectl', 'apply'], 1, output='private-data', stderr='private-data')):
                with self.assertRaises(RuntimeError):
                    RUN_COMMAND(['kubectl', 'apply'], timeout=1, log=log, private=True)
            self.assertNotIn('private-data', log.read_text())


if __name__ == '__main__':
    unittest.main()
