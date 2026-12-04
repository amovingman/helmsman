"""Owned subprocess scheduling, partial observations and bounded process cleanup.

No browser, Docker, Kubernetes, k6, VM or network activity is performed.
"""
from datetime import datetime, timezone
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]

def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    value = importlib.util.module_from_spec(spec);spec.loader.exec_module(value);return value

PERF = module('worker_parent_test', 'scripts/run-performance.py')
WORKER = module('capacity_child_test', 'scripts/performance-capacity-worker.py')


class Clock:
    def __init__(self):self.now = 1000.0
    def time(self):return self.now
    def monotonic(self):return self.now
    def sleep(self, seconds):self.now += seconds


class CapacityWorkerTests(unittest.TestCase):
    def test_worker_handoff_requires_parent_owner_and_exact_two_file_provenance(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder);(output / 'capacity').mkdir();state = output / 'state';state.mkdir()
            owner = {'runId': 'run', 'engineId': 'engine', 'nodeId': 'node'}
            (state / 'owner.json').write_text(json.dumps(owner))
            provenance = {relative: hashlib.sha256((ROOT / relative).read_bytes()).hexdigest() for relative in
                          ['scripts/run-performance.py', 'scripts/performance-capacity-worker.py']}
            token = 'private-token'
            spec = {'schemaVersion': 1, 'root': str(ROOT), 'output': str(output), 'revision': 'a' * 40,
                    'parentPid': os.getppid(), 'tokenSha256': hashlib.sha256(token.encode()).hexdigest(),
                    'owner': owner, 'sourceSha256': provenance}
            path = output / 'capacity/worker-spec.json'
            for keys in [provenance, {}, {'scripts/run-performance.py': provenance['scripts/run-performance.py']},
                         dict(provenance, unexpected='unrelated')]:
                path.write_text(json.dumps(dict(spec, sourceSha256=keys)))
                with patch.object(PERF.RUNTIME.BOOT.LOCAL, 'STATE', state), \
                     patch.dict(os.environ, {'HELMSMAN_CAPACITY_TOKEN': token, 'HELMSMAN_CAPACITY_PARENT': str(os.getppid())}):
                    if keys == provenance:self.assertEqual(WORKER.handoff(PERF, output), spec)
                    else:
                        with self.assertRaises(RuntimeError):WORKER.handoff(PERF, output)

    def fixture(self, folder):
        ctx = Mock();ctx.output = Path(folder);ctx.commands = [];ctx.safe.side_effect = str
        directory = ctx.output / 'capacity';directory.mkdir()
        summary = directory / 'k6-summary.json';summary.write_text('{}')
        (directory / 'k6-console.txt').write_text('HELMSMAN_TRAFFIC_STARTED 1000000\n')
        clock = Clock()
        process = Mock(returncode=99)
        process.poll.side_effect = lambda: None if clock.now < 1397 else 99
        console = Mock();entry = {'startedAt': datetime.fromtimestamp(1000, timezone.utc).isoformat()}
        return ctx, clock, process, (process, console, summary, entry)

    def test_capture_runs_once_at_unchanged_due_time_and_checks_its_own_k6_parent(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx, clock, process, loaded = self.fixture(folder)
            events = []
            def query(*args):events.append(('query', clock.now));clock.now += 10
            def shot(*args, **kwargs):events.append(('screenshot', clock.now));clock.now += 10
            with patch.object(WORKER, 'time', clock), patch.object(PERF, 'start_load', return_value=loaded), \
                 patch.object(PERF, 'stop_load') as stop, patch.object(PERF.MON, 'grafana_queries', side_effect=query), \
                 patch.object(PERF.MON, 'screenshot', side_effect=shot):
                result = WORKER.collect(PERF, ctx)
            self.assertEqual(events, [('query', 1240), ('screenshot', 1250)])
            self.assertTrue(result['capturedDuringSteady']);self.assertTrue(result['loadLiveAfterCapture'])
            self.assertEqual(result['loadExitCode'], 99);self.assertEqual(result['status'], 'passed')
            self.assertGreaterEqual(result['loadCompletedAtEpochSeconds'], 1397)
            stop.assert_called_once_with(loaded[0], loaded[1], loaded[3])
            self.assertTrue((ctx.output / 'capacity/worker-commands.json').is_file())

    def test_capture_failure_does_not_terminate_the_remaining_traffic_schedule(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx, clock, _, loaded = self.fixture(folder)
            stopped_at = []
            with patch.object(WORKER, 'time', clock), patch.object(PERF, 'start_load', return_value=loaded), \
                 patch.object(PERF, 'stop_load', side_effect=lambda *args: stopped_at.append(clock.now)), \
                 patch.object(PERF.MON, 'grafana_queries', side_effect=RuntimeError('query failure')), \
                 patch.object(PERF.MON, 'screenshot') as screenshot:
                result = WORKER.collect(PERF, ctx)
            screenshot.assert_not_called()
            self.assertFalse(result['capturedDuringSteady'])
            self.assertEqual(result['capture']['error'], 'query failure')
            self.assertGreaterEqual(stopped_at[0], 1397)
            self.assertEqual(result['loadExitCode'], 99)

    def test_reaped_k6_is_not_mistaken_for_a_live_pid_and_late_capture_is_rejected(self):
        for completed_during_capture in [True, False]:
            with self.subTest(completed_during_capture=completed_during_capture), tempfile.TemporaryDirectory() as folder:
                ctx, clock, process, loaded = self.fixture(folder)
                if not completed_during_capture:
                    process.poll.side_effect = None;process.poll.return_value = 99
                with patch.object(WORKER, 'time', clock), patch.object(PERF, 'start_load', return_value=loaded), \
                     patch.object(PERF, 'stop_load'), patch.object(PERF.MON, 'grafana_queries'), \
                     patch.object(PERF.MON, 'screenshot', side_effect=lambda *a, **k: setattr(clock, 'now', 1400)) as shot:
                    result = WORKER.collect(PERF, ctx)
                self.assertFalse(result['capturedDuringSteady']);self.assertFalse(result['loadLiveAfterCapture'])
                self.assertEqual(shot.call_count, int(completed_during_capture))

    def test_worker_interruption_stops_owned_load_and_preserves_failed_result(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx, clock, _, loaded = self.fixture(folder)
            clock.sleep = Mock(side_effect=InterruptedError('controlled interruption'))
            with patch.object(WORKER, 'time', clock), patch.object(PERF, 'start_load', return_value=loaded), \
                 patch.object(PERF, 'stop_load') as stop:
                with self.assertRaises(InterruptedError):WORKER.collect(PERF, ctx)
            stop.assert_called_once()
            result = json.loads((ctx.output / 'capacity/worker-result.json').read_text())
            self.assertEqual(result['status'], 'failed');self.assertFalse(result['capturedDuringSteady'])

    def test_snapshot_timeout_is_a_hole_with_partial_logs_and_fixed_15s_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = Mock();ctx.output = Path(folder);ctx.commands = [];ctx.env = {};ctx._capacity_worker_token = 'private-token'
            directory = ctx.output / 'capacity';directory.mkdir()
            process = Mock(returncode=-9)
            process.communicate.side_effect = subprocess.TimeoutExpired(['owned-observation'], 15)
            def launch(*args):
                (directory / 'observation-0001/commands.jsonl').write_text('{"resource":"apps","exitCode":0}\n')
                return process
            with patch.object(PERF, 'start_owned', side_effect=launch), \
                 patch.object(PERF, 'stop_owned', side_effect=lambda process, console: console.close()) as stop:
                result = PERF.observe_capacity(ctx, directory, 1, time.monotonic())
            self.assertEqual(result['status'], 'hole');self.assertEqual(result['reason'], 'snapshot-timeout')
            self.assertNotIn('hpas', result)
            self.assertGreater(process.communicate.call_args.kwargs['timeout'], 0)
            self.assertLessEqual(process.communicate.call_args.kwargs['timeout'], 9)
            stop.assert_called_once();self.assertTrue((directory / 'observation-0001/commands.jsonl').is_file())
            self.assertTrue(json.loads((directory / 'observation-0001/parent-result.json').read_text())['timedOut'])
            self.assertEqual(ctx.commands[0]['timeoutSeconds'], 15)

    def test_snapshot_error_retains_partial_output_without_publishing_valid_state(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = Mock();ctx.output = Path(folder);ctx.revision = 'a' * 40;ctx.safe.side_effect = str
            attempt = ctx.output / 'capacity/observation-0001';attempt.mkdir(parents=True)
            def partial(*args):
                (attempt / 'observations.jsonl').write_text('{"partial":"retained"}\n')
                raise RuntimeError('TLS handshake timeout')
            with patch.object(PERF, 'sample', side_effect=partial):
                self.assertFalse(WORKER.observe(PERF, ctx, 1, 10))
            result = json.loads((attempt / 'result.json').read_text())
            self.assertEqual(result['status'], 'failed');self.assertNotIn('record', result)
            self.assertTrue((attempt / 'observations.jsonl').is_file())

    def test_private_worker_environment_discards_registry_cloud_and_unused_signing_credentials(self):
        ctx = Mock();ctx.env = {'PATH': '/bin', 'DEMO_PASSWORD': 'fixture-password', 'AUTH_SIGNING_KEY': 'not-needed',
                               'GHCR_TOKEN': 'registry-secret', 'AWS_SESSION_TOKEN': 'cloud-secret', 'K6_DURATION': '1s'}
        ctx.password = 'grafana-password'
        capture = PERF.worker_environment(ctx, 'handoff-token', capture=True)
        self.assertEqual(capture['HELMSMAN_GRAFANA_PASSWORD'], 'grafana-password')
        self.assertEqual(capture['DEMO_PASSWORD'], 'fixture-password')
        self.assertFalse(any(key in capture for key in ['GHCR_TOKEN', 'AWS_SESSION_TOKEN', 'AUTH_SIGNING_KEY', 'K6_DURATION']))
        observation = PERF.worker_environment(ctx, 'handoff-token')
        self.assertNotIn('DEMO_PASSWORD', observation);self.assertNotIn('HELMSMAN_GRAFANA_PASSWORD', observation)


class OwnedCapacityProcessTests(unittest.TestCase):
    def test_sigterm_during_popen_is_deferred_until_group_registration(self):
        process = Mock(pid=43210);events = []
        def previous(*args):
            self.assertIn(43210, PERF._OWNED_CHILDREN)
            events.append('interrupt-after-registration')
            raise InterruptedError('deferred interrupt')
        def spawn(*args, **kwargs):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            events.append('popen-return');return process
        original = signal.signal(signal.SIGTERM, previous)
        try:
            with patch.dict(PERF._OWNED_CHILDREN, {}, clear=True), \
                 patch.object(PERF.subprocess, 'Popen', side_effect=spawn), patch.object(PERF, 'stop_owned') as stop:
                with self.assertRaises(InterruptedError):PERF.start_owned(['owned-helper'], {}, Mock())
                self.assertIs(signal.getsignal(signal.SIGTERM), previous)
                stop.assert_called_once_with(process, unittest.mock.ANY)
        finally:signal.signal(signal.SIGTERM, original)
        self.assertEqual(events, ['popen-return', 'interrupt-after-registration'])

    def test_sigterm_stops_every_registered_session_before_any_slow_drain(self):
        with patch.dict(PERF._OWNED_CHILDREN, {43210: Mock(), 43211: Mock()}, clear=True), \
             patch.object(PERF.signal, 'signal'), patch.object(PERF.os, 'killpg') as kill:
            with self.assertRaises(InterruptedError):PERF.capacity_interrupted()
        self.assertEqual(kill.call_args_list, [call(pid, sig) for sig in (signal.SIGTERM, signal.SIGKILL)
                                              for pid in (43210, 43211)])

    def test_term_timeout_and_interruption_always_kill_and_boundedly_drain_owned_group(self):
        for failure in [subprocess.TimeoutExpired(['helper'], 3), KeyboardInterrupt()]:
            with self.subTest(failure=type(failure).__name__):
                process = Mock(pid=43210);process.communicate.side_effect = [failure, (None, None)]
                console = Mock()
                with patch.object(PERF.os, 'killpg') as kill:
                    if isinstance(failure, KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):PERF.stop_owned(process, console)
                    else:PERF.stop_owned(process, console)
                self.assertEqual(kill.call_args_list, [call(43210, signal.SIGTERM), call(43210, signal.SIGKILL)])
                self.assertEqual(process.communicate.call_args_list, [call(timeout=3), call(timeout=3)])
                console.close.assert_called_once()

    def test_real_owned_python_descendant_ignoring_term_is_stopped_before_return(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder);pidfile = path / 'owned-child.pid'
            child = ('import os,signal,time;from pathlib import Path;'
                     'signal.signal(signal.SIGTERM,signal.SIG_IGN);'
                     'Path(' + repr(str(pidfile)) + ').write_text(str(os.getpid()));time.sleep(30)')
            parent = ('import subprocess,sys,time;from pathlib import Path;'
                      'subprocess.Popen([sys.executable,"-c",' + repr(child) + ']);'
                      'p=Path(' + repr(str(pidfile)) + ');'
                      '\nfor i in range(200):\n if p.exists():break\n time.sleep(.01)\n')
            console = (path / 'console.txt').open('w')
            process = PERF.start_owned([sys.executable, '-c', parent], dict(os.environ), console)
            try:
                process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0);self.assertTrue(pidfile.is_file())
                child_pid = int(pidfile.read_text())
            finally:PERF.stop_owned(process, console)
            # The orphan may briefly remain as a zombie pending launchd/init reaping.
            # A dead zombie cannot execute or hold a future environment open.
            state = subprocess.run(['ps', '-o', 'stat=', '-p', str(child_pid)], capture_output=True, text=True, timeout=3)
            self.assertTrue(state.returncode != 0 or state.stdout.strip().startswith('Z'), state.stdout)

    def test_real_outer_term_then_three_second_kill_cannot_leave_owned_sessions_running(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder);worker_pid = path / 'worker.pid';descendant_pid = path / 'descendant.pid';ready = path / 'ready'
            stubborn = ('import os,signal,time;from pathlib import Path;signal.signal(signal.SIGTERM,signal.SIG_IGN);'
                        'Path(' + repr(str(descendant_pid)) + ').write_text(str(os.getpid()));time.sleep(30)')
            worker = ('import os,signal,subprocess,sys,time;from pathlib import Path;signal.signal(signal.SIGTERM,signal.SIG_IGN);'
                      'Path(' + repr(str(worker_pid)) + ').write_text(str(os.getpid()));'
                      'subprocess.Popen([sys.executable,"-c",' + repr(stubborn) + ']);time.sleep(30)')
            core = ('import importlib.util,os,signal,sys,time;from pathlib import Path\n'
                    's=importlib.util.spec_from_file_location("owned_core",' + repr(str(ROOT / 'scripts/run-performance.py')) + ')\n'
                    'p=importlib.util.module_from_spec(s);s.loader.exec_module(p)\n'
                    'signal.signal(signal.SIGTERM,p.capacity_interrupted)\n'
                    'log=open(' + repr(str(path / 'inner-console.txt')) + ',"w")\n'
                    'child=p.start_owned([sys.executable,"-c",' + repr(worker) + '],dict(os.environ),log)\n'
                    'try:\n'
                    ' for i in range(500):\n'
                    '  if Path(' + repr(str(descendant_pid)) + ').exists():break\n'
                    '  time.sleep(.01)\n'
                    ' Path(' + repr(str(ready)) + ').write_text("ready")\n'
                    ' time.sleep(30)\n'
                    'finally:p.stop_owned(child,log)\n')
            console = (path / 'outer-console.txt').open('w')
            process = subprocess.Popen([sys.executable, '-c', core], cwd=ROOT, stdout=console,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            try:
                deadline = time.monotonic() + 6
                while not ready.exists() and process.poll() is None and time.monotonic() < deadline:time.sleep(.01)
                self.assertTrue(ready.exists(), (path / 'outer-console.txt').read_text())
                os.killpg(process.pid, signal.SIGTERM)
                try:process.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL);process.communicate(timeout=3)
                self.assertNotEqual(process.returncode, 0)
                for pidfile in [worker_pid, descendant_pid]:
                    state = subprocess.run(['ps', '-o', 'stat=', '-p', pidfile.read_text().strip()],
                                           capture_output=True, text=True, timeout=3)
                    self.assertTrue(state.returncode != 0 or state.stdout.strip().startswith('Z'), state.stdout)
            finally:
                if worker_pid.exists():
                    try:os.killpg(int(worker_pid.read_text()), signal.SIGKILL)
                    except ProcessLookupError:pass
                if process.poll() is None:os.killpg(process.pid, signal.SIGKILL);process.communicate(timeout=3)
                console.close()


if __name__ == '__main__':unittest.main()
