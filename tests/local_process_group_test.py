"""Only the explicitly isolated helper's new process group may be terminated."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('local_group_reproduction', ROOT / 'scripts/check-local-reproduction.py')
REPRO = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(REPRO)


class LocalProcessGroupTests(unittest.TestCase):
    def runner(self, folder):
        runner = object.__new__(REPRO.Reproduction)
        runner.output = folder;runner.checkout = folder / 'checkout'
        runner.env = {'SAFE': 'value'};runner.commands = [];runner.secrets = ['private-value']
        return runner

    def process(self, values):
        value = Mock(pid=43210, returncode=0)
        value.communicate.side_effect = values
        return value

    def test_default_command_keeps_the_existing_direct_subprocess_behavior(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.runner(Path(folder));completed = subprocess.CompletedProcess(['helper'], 0, 'direct\n', '')
            with patch.object(REPRO.subprocess, 'run', return_value=completed) as run, \
                 patch.object(REPRO.subprocess, 'Popen') as popen, patch.object(REPRO.os, 'killpg') as kill:
                self.assertEqual(runner.command(['helper']), 'direct')
            run.assert_called_once_with(['helper'], cwd=REPRO.ROOT, env=runner.env,
                                        text=True, capture_output=True, timeout=180)
            popen.assert_not_called();kill.assert_not_called()

    def test_normal_direct_child_exit_still_stops_leaked_descendants(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.runner(Path(folder));process = self.process([('done\n', ''), ('done\n', ''), ('done\n', '')])
            with patch.object(REPRO.subprocess, 'Popen', return_value=process) as popen, \
                 patch.object(REPRO.subprocess, 'run') as direct, patch.object(REPRO.os, 'killpg') as kill:
                self.assertEqual(runner.command(['helper'], isolated=True), 'done')
            self.assertTrue(popen.call_args.kwargs['start_new_session'])
            self.assertEqual(popen.call_args.kwargs['stdout'], subprocess.PIPE)
            direct.assert_not_called()
            self.assertEqual(kill.call_args_list, [call(process.pid, REPRO.signal.SIGTERM), call(process.pid, REPRO.signal.SIGKILL)])
            self.assertTrue(runner.commands[0]['isolatedProcessGroup'])
            self.assertEqual(runner.commands[0]['exitCode'], 0)

    def test_timeout_terminates_group_and_preserves_captured_sanitized_output(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.runner(Path(folder))
            failure = subprocess.TimeoutExpired(['helper'], 7, output=b'partial private-value', stderr=b' error')
            process = self.process([failure, ('after-term', ''), ('after-kill', '')])
            with patch.object(REPRO.subprocess, 'Popen', return_value=process), patch.object(REPRO.os, 'killpg') as kill:
                with self.assertRaises(REPRO.ReproductionError):runner.command(['helper'], timeout=7, isolated=True)
            self.assertEqual(kill.call_args_list, [call(43210, REPRO.signal.SIGTERM), call(43210, REPRO.signal.SIGKILL)])
            self.assertTrue(runner.commands[0]['timedOut'])
            self.assertIn('partial [REDACTED] error', (Path(folder) / 'command-1.txt').read_text())
            self.assertIsNone(runner.commands[0]['exitCode'])

    def test_interruption_stops_group_before_propagating_the_same_error(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.runner(Path(folder));failure = InterruptedError('stop requested')
            process = self.process([failure, ('', ''), ('', '')])
            with patch.object(REPRO.subprocess, 'Popen', return_value=process), patch.object(REPRO.os, 'killpg') as kill:
                with self.assertRaises(InterruptedError) as raised:runner.command(['helper'], isolated=True)
            self.assertIs(raised.exception, failure)
            self.assertEqual(kill.call_args_list, [call(43210, REPRO.signal.SIGTERM), call(43210, REPRO.signal.SIGKILL)])
            self.assertEqual(process.communicate.call_count, 3)

    def test_exited_groups_are_not_errors_and_every_drain_is_bounded(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.runner(Path(folder));process = self.process([('done', ''), ('done', ''), ('done', '')])
            with patch.object(REPRO.subprocess, 'Popen', return_value=process), \
                 patch.object(REPRO.os, 'killpg', side_effect=ProcessLookupError):
                self.assertEqual(runner.command(['helper'], isolated=True), 'done')
            self.assertTrue(all(0 < entry.kwargs['timeout'] <= 180 for entry in process.communicate.call_args_list))

    def test_term_timeout_still_kills_and_drains_the_owned_group(self):
        with tempfile.TemporaryDirectory() as folder:
            runner = self.runner(Path(folder))
            process = self.process([('done', ''), subprocess.TimeoutExpired(['helper'], 3), ('done', '')])
            with patch.object(REPRO.subprocess, 'Popen', return_value=process), patch.object(REPRO.os, 'killpg') as kill:
                self.assertEqual(runner.command(['helper'], isolated=True), 'done')
            self.assertEqual(kill.call_args_list[-1], call(43210, REPRO.signal.SIGKILL))
            self.assertEqual(process.communicate.call_count, 3)


if __name__ == '__main__':unittest.main()
