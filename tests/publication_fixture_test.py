"""Registry fixture ownership guards; no Docker engine or network operations."""
import copy
import http.client
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import MagicMock, patch

SPEC = importlib.util.spec_from_file_location('publication_registry_fixture', Path(__file__).resolve().parents[1] / 'scripts/registry-fixture.py')
fixture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fixture)


class RegistryFixtureSafetyTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_dir = Path(directory.name)
        self.run_id = 'a' * 32
        self.name = 'helmsman-registry-' + self.run_id
        self.state = {'fixtureRunId': self.run_id, 'engineId': 'engine', 'containerName': self.name, 'volumeName': self.name,
                      'containerId': 'c' * 64, 'volumeCreatedAt': '2026-11-24T00:00:00Z', 'hostRegistry': '127.0.0.1:32768', 'repositoryPrefix': '127.0.0.1:32768/helmsman'}
        self.container = {'Id': self.state['containerId'], 'Name': '/' + self.name, 'Config': {'Labels': fixture.labels(self.state)},
                          'State': {'Running': True}, 'NetworkSettings': {'Ports': {'5000/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '32768'}]}}}
        self.volume = {'Labels': fixture.labels(self.state), 'CreatedAt': self.state['volumeCreatedAt']}
        self.commands = []
        for name, value in [('STATE', self.state_dir), ('STATE_FILE', self.state_dir / 'registry.json')]:
            p = patch.object(fixture, name, value)
            p.start()
            self.addCleanup(p.stop)
        fixture.save(self.state)

    def fake_run(self, command, **kwargs):
        self.commands.append(command)
        if command[:3] == ['docker', 'container', 'ls']:
            return self.state['containerId'] + '\n'
        if command[:2] == ['docker', 'inspect']:
            return json.dumps([self.container])
        if command[:3] == ['docker', 'volume', 'ls']:
            return self.name + '\n'
        if command[:3] == ['docker', 'volume', 'inspect']:
            return json.dumps([self.volume])
        if command[:2] == ['docker', 'rm'] or command[:3] == ['docker', 'volume', 'rm']:
            return ''
        raise AssertionError(command)

    def test_wrong_engine_refuses_before_resource_inspection_or_deletion(self):
        with patch.object(fixture.LOCAL, 'engine_id', return_value='other'), patch.object(fixture.LOCAL, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'engine identity'):
                fixture.cleanup(self.state)
        run.assert_not_called()
        self.assertTrue(fixture.STATE_FILE.exists())

    def test_state_cannot_redirect_target_names_or_nonlocal_endpoint(self):
        bad_states = [dict(self.state, containerName='unrelated'), dict(self.state, volumeName='unrelated'),
                      dict(self.state, fixtureRunId='--all'), dict(self.state, hostRegistry='0.0.0.0:5000'),
                      dict(self.state, hostRegistry='127.0.0.1:65536'), dict(self.state, repositoryPrefix='elsewhere')]
        for state in bad_states:
            with self.subTest(state=state), patch.object(fixture.LOCAL, 'engine_id') as engine:
                with self.assertRaises(RuntimeError):
                    fixture.verify_engine(state)
                engine.assert_not_called()

    def test_loopback_endpoint_rejects_public_multiple_and_invalid_bindings(self):
        self.assertEqual(fixture.endpoint(self.container), '127.0.0.1:32768')
        for bindings in [[], [{'HostIp': '0.0.0.0', 'HostPort': '5000'}], [{'HostIp': '127.0.0.1', 'HostPort': 'bad'}],
                         [{'HostIp': '127.0.0.1', 'HostPort': '5000'}, {'HostIp': '::', 'HostPort': '5000'}]]:
            container = copy.deepcopy(self.container)
            container['NetworkSettings']['Ports']['5000/tcp'] = bindings
            with self.assertRaises(RuntimeError):
                fixture.endpoint(container)

    def test_foreign_or_recreated_container_refuses_cleanup(self):
        for mutation in [('Id', 'd' * 64), ('Name', '/foreign')]:
            self.container[mutation[0]] = mutation[1]
            self.commands.clear()
            with patch.object(fixture.LOCAL, 'engine_id', return_value='engine'), patch.object(fixture.LOCAL, 'run', side_effect=self.fake_run):
                with self.assertRaisesRegex(RuntimeError, 'mismatch'):
                    fixture.cleanup(self.state)
            self.assertFalse(any(command[:2] == ['docker', 'rm'] for command in self.commands))
        self.container['Id'] = self.state['containerId']
        self.container['Name'] = '/' + self.name
        self.container['Config']['Labels'] = {}
        with patch.object(fixture.LOCAL, 'engine_id', return_value='engine'), patch.object(fixture.LOCAL, 'run', side_effect=self.fake_run):
            with self.assertRaisesRegex(RuntimeError, 'ownership'):
                fixture.cleanup(self.state)

    def test_foreign_or_recreated_volume_is_detected_before_container_deletion(self):
        for change in [{'Labels': {}}, {'CreatedAt': 'different'}]:
            with self.subTest(change=change):
                self.volume.update(change)
                self.commands.clear()
                with patch.object(fixture.LOCAL, 'engine_id', return_value='engine'), patch.object(fixture.LOCAL, 'run', side_effect=self.fake_run):
                    with self.assertRaisesRegex(RuntimeError, 'mismatch'):
                        fixture.cleanup(self.state)
                self.assertFalse(any(command[:2] == ['docker', 'rm'] for command in self.commands))
                self.assertTrue(fixture.STATE_FILE.exists())
                self.volume = {'Labels': fixture.labels(self.state), 'CreatedAt': self.state['volumeCreatedAt']}

    def test_verified_cleanup_removes_only_exact_owned_objects_and_then_record(self):
        with patch.object(fixture.LOCAL, 'engine_id', return_value='engine'), patch.object(fixture.LOCAL, 'run', side_effect=self.fake_run):
            fixture.cleanup(self.state)
        deletes = [command for command in self.commands if command[:2] == ['docker', 'rm'] or command[:3] == ['docker', 'volume', 'rm']]
        self.assertEqual(deletes, [['docker', 'rm', '--force', self.state['containerId']], ['docker', 'volume', 'rm', self.name]])
        self.assertFalse(fixture.STATE_FILE.exists())

    def test_partial_cleanup_failure_retains_record_for_retry(self):
        def interrupted(command, **kwargs):
            if command[:3] == ['docker', 'volume', 'rm']:
                raise RuntimeError('volume removal interrupted')
            return self.fake_run(command, **kwargs)
        with patch.object(fixture.LOCAL, 'engine_id', return_value='engine'), patch.object(fixture.LOCAL, 'run', side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                fixture.cleanup(self.state)
        self.assertTrue(fixture.STATE_FILE.exists())

    def test_start_refuses_existing_record_before_docker_or_network_operations(self):
        with patch.object(fixture.LOCAL, 'run') as run, patch.object(fixture.LOCAL, 'engine_id') as engine:
            with self.assertRaisesRegex(RuntimeError, 'record exists'):
                fixture.start()
        run.assert_not_called()
        engine.assert_not_called()

    def test_invalid_explicit_run_id_refuses_before_engine_or_network_operations(self):
        fixture.STATE_FILE.unlink()
        for value in ('--all', 'a' * 31, 'A' * 32, '../another', 'a' * 33):
            with self.subTest(value=value), patch.object(fixture.LOCAL, 'engine_id') as engine, patch.object(fixture.LOCAL, 'run') as run:
                with self.assertRaisesRegex(RuntimeError, 'run ID'):
                    fixture.start(value)
                engine.assert_not_called()
                run.assert_not_called()

    def test_ready_retries_remote_disconnect_and_connection_failure(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.headers = {'Docker-Distribution-Api-Version': 'registry/2.0'}
        opener = MagicMock()
        opener.open.side_effect = [http.client.RemoteDisconnected('startup connection closed'), ConnectionError('startup retry'), response]
        with patch.object(fixture, 'build_opener', return_value=opener), patch.object(fixture.time, 'sleep') as sleep:
            fixture.ready('127.0.0.1:32768')
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_startup_log_capture_is_bounded_and_uses_only_verified_container_id(self):
        def logged(command, **kwargs):
            kwargs['log'].write_text('stdout\n' + 'e' * 40000)
            return 'stdout\n'
        with patch.object(fixture, 'verify_engine'), patch.object(fixture, 'resource_snapshot', return_value=(self.container, self.volume)), patch.object(fixture.LOCAL, 'run', side_effect=logged) as run:
            fixture.capture_startup_logs(self.state)
        path = self.state_dir / 'runs' / (self.run_id + '-startup.txt')
        run.assert_called_once_with(['docker', 'logs', '--tail', '80', '--timestamps', self.state['containerId']], timeout=10, log=path)
        self.assertEqual(len(path.read_text()), 32768)
        self.assertEqual(path.read_text(), 'e' * 32768)

    def test_startup_logs_do_not_read_from_a_changed_engine(self):
        with patch.object(fixture, 'verify_engine', side_effect=RuntimeError('engine identity mismatch')), patch.object(fixture.LOCAL, 'run') as run:
            fixture.capture_startup_logs(self.state)
        run.assert_not_called()
        path = self.state_dir / 'runs' / (self.run_id + '-startup.txt')
        self.assertEqual(path.read_text(), 'Owned registry startup log capture unavailable: RuntimeError\n')

    def test_interrupted_create_can_cleanup_its_labeled_container_without_a_saved_id(self):
        fixture.STATE_FILE.unlink()
        created = {'volume': False, 'container': False}
        def run(command, **kwargs):
            self.commands.append(command)
            if command[:3] == ['docker', 'info', '--format']:
                return 'arm64'
            if command[:2] == ['docker', 'pull']:
                return ''
            if command[:3] == ['docker', 'image', 'inspect']:
                return json.dumps([{'Id': 'sha256:' + 'b' * 64, 'Os': 'linux', 'Architecture': 'arm64'}])
            if command[:3] == ['docker', 'volume', 'ls']:
                return self.name + '\n' if created['volume'] else ''
            if command[:3] == ['docker', 'volume', 'create']:
                created['volume'] = True
                return self.name
            if command[:3] == ['docker', 'volume', 'inspect']:
                return json.dumps([self.volume])
            if command[:2] == ['docker', 'create']:
                record = json.loads(fixture.STATE_FILE.read_text())
                self.assertEqual(record['fixtureRunId'], self.run_id)
                self.assertEqual(record['volumeCreatedAt'], self.volume['CreatedAt'])
                self.assertNotIn('containerId', record)
                created['container'] = True
                raise RuntimeError('interrupted Docker create')
            if command[:3] == ['docker', 'container', 'ls']:
                return self.state['containerId'] + '\n' if created['container'] else ''
            if command[:2] == ['docker', 'inspect']:
                return json.dumps([self.container])
            if command[:2] == ['docker', 'rm'] or command[:3] == ['docker', 'volume', 'rm']:
                return ''
            raise AssertionError(command)
        with patch.object(fixture.LOCAL, 'engine_id', return_value='engine'), patch.object(fixture.LOCAL, 'run', side_effect=run), patch.object(fixture.uuid, 'uuid4') as new_id:
            new_id.return_value.hex = self.run_id
            with self.assertRaisesRegex(RuntimeError, 'interrupted Docker create'):
                fixture.start()
        self.assertIn(['docker', 'rm', '--force', self.state['containerId']], self.commands)
        self.assertIn(['docker', 'volume', 'rm', self.name], self.commands)
        self.assertFalse(fixture.STATE_FILE.exists())

    def test_seed_has_only_registry_directories_owned_by_nonroot_runtime(self):
        with tarfile.open(fileobj=io.BytesIO(fixture.volume_seed())) as archive:
            members = archive.getmembers()
        self.assertEqual([member.name for member in members], ['.', 'data'])
        self.assertTrue(all(member.isdir() and member.uid == member.gid == 65532 and member.mode == 0o755 for member in members))

    def test_concurrent_fixture_operation_is_refused_and_lock_is_released(self):
        with fixture.operation_lock():
            with self.assertRaisesRegex(RuntimeError, 'operation'):
                with fixture.operation_lock():
                    self.fail('acquired conflicting fixture lock')
        with fixture.operation_lock():
            pass


if __name__ == '__main__':
    unittest.main()
