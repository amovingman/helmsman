"""Measured readiness clocks and complete-vs-missed rollout evidence."""
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
import tempfile
import json

from performance_summary_test import fixture as capacity_fixture

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('local_evidence_runtime_test', ROOT / 'scripts/run-performance.py')
PERF = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(PERF)


def summary(successes=4500, failures=0, drops=0):
    count = successes + failures
    metrics = {}
    for name, value in [('business_requests', count), ('business_successes', successes), ('business_failures', failures),
                        ('dropped_iterations', drops), ('request_timeouts', 0), ('iterations', count), ('http_reqs', count + 1)]:
        metrics[name] = {'type': 'counter', 'values': {'count': value}}
    metrics['checks'] = {'type': 'rate', 'values': {'passes': successes, 'fails': failures, 'rate': successes / count}}
    metrics['http_req_failed'] = {'type': 'rate', 'values': {'passes': failures, 'fails': successes + 1, 'rate': failures / (count + 1)}}
    metrics['http_req_duration{workload:order-read}'] = {'type': 'trend', 'values': {'p(99)': 15}}
    return {'metrics': metrics, 'state': {'testRunDurationMs': 180000}}


def trial(seconds=30, clean=True):
    at = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)
    return {'evidenceComplete': True, 'observerStartedAt': (at - timedelta(seconds=30)).isoformat(),
            'deploymentCommitAt': at.isoformat(), 'readyObservedAt': (at + timedelta(seconds=seconds)).isoformat(),
            'deploymentCommitToObservedReadySeconds': seconds, 'wallMinusMonotonicSeconds': .001,
            'traffic': {'availabilityGoalMet': clean}}


class PerformanceRuntimeTests(unittest.TestCase):
    def test_slow_observation_cannot_starve_the_owned_load_capture_clock(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = Mock();ctx.output = Path(folder);ctx.commands = [];ctx.meta = {}
            clock = [1000.0]
            process = Mock(returncode=0, pid=12345)
            process.poll.side_effect = lambda: None if clock[0] < 1400 else 0
            capture = {'startedAtEpochSeconds': 1240, 'completedAtEpochSeconds': 1260,
                       'derivedSteadyStartEpochSeconds': 1090, 'derivedSteadyEndEpochSeconds': 1390,
                       'wallMinusMonotonicSeconds': 0}
            worker_result = {'status': 'passed', 'loadExitCode': 99, 'loadStartedAtEpochSeconds': 1000,
                             'loadCompletedAtEpochSeconds': 1397, 'firstSuccessfulPreparationRequestAt': 1000,
                             'capture': capture, 'capturedDuringSteady': True, 'loadLiveAfterCapture': True}
            record = {'at': '1970-01-01T00:23:20+00:00', 'hpas': [
                {'name': name, 'fullyReady': True, 'readyReplicas': minimum, 'desiredReplicas': minimum,
                 'metricsValid': True, 'cpuUtilization': 5} for name, minimum in PERF.RUNTIME.SCALING.MINIMA.items()]}

            def load(*args):
                directory = ctx.output / 'capacity'
                summary_path = directory / 'k6-summary.json';summary_path.write_text('{}')
                (directory / 'k6-console.txt').write_text('HELMSMAN_TRAFFIC_STARTED 1000000\n')
                (directory / 'worker-result.json').write_text(json.dumps(worker_result))
                return process, Mock(), summary_path, {'startedAt': datetime.fromtimestamp(1000, timezone.utc).isoformat()}

            def blocked_sample(*args):
                clock[0] = 1400  # A sample started before due finishes after the steady window.
                return record, None

            def launch(*args):
                load()
                return process, Mock(), {'startedAt': datetime.fromtimestamp(1000, timezone.utc).isoformat()}

            with patch.object(PERF, 'start_load', side_effect=load), patch.object(PERF, 'sample', side_effect=blocked_sample), \
                 patch.object(PERF, 'launch_capacity_worker', side_effect=launch, create=True), \
                 patch.object(PERF, 'observe_capacity', side_effect=lambda *a: blocked_sample()[0], create=True), \
                 patch.object(PERF, 'stop_owned', create=True), patch.object(PERF, 'stop_load'), \
                 patch.object(PERF.SUMMARY, 'analyze_summary', return_value={'evidenceComplete': True, 'targetMet': False}), \
                 patch.object(PERF.MON, 'grafana_queries'), patch.object(PERF.MON, 'screenshot'), \
                 patch.object(PERF.time, 'time', side_effect=lambda: clock[0]), \
                 patch.object(PERF.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(PERF.time, 'sleep'):
                result = PERF.capacity(ctx)
            self.assertTrue(result['screenshotCapturedDuringSteady'])
            self.assertEqual(result['capture']['startedAtEpochSeconds'], 1240)
            self.assertFalse(result['scaling']['gateway']['readyScaleOutObserved'])

    def test_capture_requires_live_traffic_and_both_timestamps_inside_steady(self):
        good = {'startedAtEpochSeconds': 1200, 'completedAtEpochSeconds': 1220,
                'derivedSteadyStartEpochSeconds': 1000, 'derivedSteadyEndEpochSeconds': 1300, 'wallMinusMonotonicSeconds': .001}
        self.assertTrue(PERF.capture_is_live(good, True))
        self.assertFalse(PERF.capture_is_live(good, False))
        for change in [{'completedAtEpochSeconds': 1301}, {'startedAtEpochSeconds': 1000}, {'wallMinusMonotonicSeconds': 2}]:
            self.assertFalse(PERF.capture_is_live(dict(good, **change), True))

    def capacity_fixture(self, folder, data=None):
        ctx = Mock();ctx.output = Path(folder);ctx.meta = {};ctx.commands = []
        ctx.safe.side_effect = str
        process = Mock(returncode=0, pid=43210);process.poll.side_effect = [None, 0]
        capture = {'startedAtEpochSeconds': 1240, 'completedAtEpochSeconds': 1260,
                   'derivedSteadyStartEpochSeconds': 1090, 'derivedSteadyEndEpochSeconds': 1390,
                   'wallMinusMonotonicSeconds': 0}
        worker = {'status': 'passed', 'loadExitCode': 99, 'loadStartedAtEpochSeconds': 1000,
                  'loadCompletedAtEpochSeconds': 1397, 'firstSuccessfulPreparationRequestAt': 1000,
                  'capture': capture, 'capturedDuringSteady': True, 'loadLiveAfterCapture': True}
        def launch(*args):
            directory = ctx.output / 'capacity'
            (directory / 'k6-summary.json').write_text(json.dumps(data if data is not None else capacity_fixture(dropped=20000, p99=300)))
            (directory / 'worker-result.json').write_text(json.dumps(worker))
            return process, Mock(), {'startedAt': datetime.fromtimestamp(1000, timezone.utc).isoformat()}
        return ctx, process, launch

    def test_complete_capacity_miss_is_saved_even_without_scaling_witness(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx, process, launch = self.capacity_fixture(folder)
            order = []
            def observation(*args):
                order.append('observation-error');raise RuntimeError('API TLS handshake timeout')
            with patch.object(PERF, 'launch_capacity_worker', side_effect=launch), \
                 patch.object(PERF, 'observe_capacity', side_effect=observation), \
                 patch.object(PERF, 'stop_owned', side_effect=lambda *args: order.append('worker-cleanup')), \
                 patch.object(PERF.time, 'sleep'):
                result = PERF.capacity(ctx)
            saved = json.loads((ctx.output / 'capacity/analysis.json').read_text())
            self.assertTrue(saved['evidenceComplete']);self.assertFalse(saved['targetMet'])
            self.assertEqual(saved['steady']['successfulRequests'], 580000)
            self.assertAlmostEqual(saved['steady']['successfulRequestsPerSecond'], 580000 / 300)
            self.assertFalse(saved['scaling']['gateway']['readyScaleOutObserved'])
            self.assertIsNone(saved['scaling']['gateway']['peakReadyReplicas'])
            self.assertEqual(saved['observations']['holes'], 1)
            self.assertFalse(saved['observations']['observationComplete'])
            self.assertTrue(result['screenshotCapturedDuringSteady'])
            self.assertEqual(order, ['observation-error', 'worker-cleanup'])
            self.assertEqual(process.poll.call_count, 2)  # Worker, not the observation, completed the load.

    def test_partial_summary_is_still_rejected_without_dividing_partial_counts_by_300(self):
        with tempfile.TemporaryDirectory() as folder:
            data = capacity_fixture();data['state']['testRunDurationMs'] = 317000
            ctx, _, launch = self.capacity_fixture(folder, data)
            with patch.object(PERF, 'launch_capacity_worker', side_effect=launch), \
                 patch.object(PERF, 'observe_capacity', side_effect=RuntimeError('TLS timeout')), \
                 patch.object(PERF, 'stop_owned'), patch.object(PERF.time, 'sleep'):
                with self.assertRaisesRegex(ValueError, 'did not complete'):
                    PERF.capacity(ctx)
            self.assertEqual(json.loads((ctx.output / 'capacity/k6-summary.json').read_text()), data)
            self.assertFalse((ctx.output / 'capacity/analysis.json').exists())

    def test_parent_interruption_stops_worker_before_propagating(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx, _, launch = self.capacity_fixture(folder)
            with patch.object(PERF, 'launch_capacity_worker', side_effect=launch), \
                 patch.object(PERF, 'observe_capacity', side_effect=KeyboardInterrupt), \
                 patch.object(PERF, 'stop_owned') as stop:
                with self.assertRaises(KeyboardInterrupt):PERF.capacity(ctx)
            stop.assert_called_once()
            self.assertTrue((ctx.output / 'capacity/worker-parent-result.json').is_file())

    def test_parent_worker_deadline_stops_group_and_preserves_complete_numerical_analysis(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx, _, launch = self.capacity_fixture(folder)
            with patch.object(PERF, 'launch_capacity_worker', side_effect=launch), \
                 patch.object(PERF.time, 'monotonic', side_effect=[0, 541]), \
                 patch.object(PERF, 'stop_owned') as stop:
                with self.assertRaisesRegex(RuntimeError, 'exceeded its deadline'):PERF.capacity(ctx)
            stop.assert_called_once()
            self.assertTrue(json.loads((ctx.output / 'capacity/analysis.json').read_text())['evidenceComplete'])
            self.assertTrue(json.loads((ctx.output / 'capacity/worker-parent-result.json').read_text())['timedOut'])

    def test_interrupted_partial_summary_keeps_original_error_and_records_arithmetic_rejection(self):
        with tempfile.TemporaryDirectory() as folder:
            data = capacity_fixture();data['state']['testRunDurationMs'] = 317000
            ctx, _, launch = self.capacity_fixture(folder, data)
            failure = InterruptedError('outer core interrupted')
            with patch.object(PERF, 'launch_capacity_worker', side_effect=launch), \
                 patch.object(PERF, 'observe_capacity', side_effect=KeyboardInterrupt), \
                 patch.object(PERF, 'stop_owned'):
                with self.assertRaises(KeyboardInterrupt):PERF.capacity(ctx)
            rejected = json.loads((ctx.output / 'capacity/analysis-error.json').read_text())
            self.assertEqual(rejected['status'], 'rejected');self.assertIn('did not complete', rejected['error'])

    def test_after_load_observation_is_never_a_scale_out_witness(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx, _, launch = self.capacity_fixture(folder)
            record = {'status': 'complete', 'startedAtEpochSeconds': 1390, 'completedAtEpochSeconds': 1398,
                      'hpas': [{'name': name, 'fullyReady': True, 'readyReplicas': 4, 'desiredReplicas': 4,
                                'metricsValid': True, 'cpuUtilization': 90} for name in PERF.RUNTIME.SCALING.MINIMA]}
            with patch.object(PERF, 'launch_capacity_worker', side_effect=launch), \
                 patch.object(PERF, 'observe_capacity', return_value=record), \
                 patch.object(PERF, 'stop_owned'), patch.object(PERF.time, 'sleep'):
                result = PERF.capacity(ctx)
            self.assertEqual(result['observations']['outsideLoadLifetime'], 1)
            self.assertFalse(result['scaling']['gateway']['readyScaleOutObserved'])

    def test_delayed_capture_reap_does_not_extend_valid_observation_window(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx, _, launch = self.capacity_fixture(folder)
            def late_reap(*args):
                result = launch(*args)
                path = ctx.output / 'capacity/worker-result.json'
                worker = json.loads(path.read_text());worker['loadCompletedAtEpochSeconds'] = 1600
                path.write_text(json.dumps(worker));return result
            record = {'status': 'complete', 'startedAtEpochSeconds': 1400, 'completedAtEpochSeconds': 1415,
                      'hpas': [{'name': name, 'fullyReady': True, 'readyReplicas': 4, 'desiredReplicas': 4,
                                'metricsValid': True, 'cpuUtilization': 90} for name in PERF.RUNTIME.SCALING.MINIMA]}
            with patch.object(PERF, 'launch_capacity_worker', side_effect=late_reap), \
                 patch.object(PERF, 'observe_capacity', return_value=record), \
                 patch.object(PERF, 'stop_owned'), patch.object(PERF.time, 'sleep'):
                result = PERF.capacity(ctx)
            self.assertEqual(result['observations']['outsideLoadLifetime'], 1)
            self.assertFalse(result['scaling']['gateway']['readyScaleOutObserved'])

    def test_capacity_only_phase_does_not_repeat_validated_rollout_trials(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = Mock();ctx.meta = {'status': 'failed'};ctx.checkout = 'a' * 40;ctx.revision = 'b' * 40
            ctx.run.side_effect = ['business passed', ctx.checkout, '']
            with patch.object(PERF.sys, 'argv', ['run-performance.py', '--phase', 'capacity', '--output', folder]), \
                 patch.object(PERF.RUNTIME.UPDATE, 'fresh_output', return_value=Path(folder)), \
                 patch.object(PERF.RUNTIME, 'Runtime', return_value=ctx), \
                 patch.object(PERF.MON, 'verify_monitoring') as monitor, \
                 patch.object(PERF.INGRESS, 'wait_for_ingress', return_value={'status': 'passed'}) as ingress, \
                 patch.object(PERF, 'capacity', return_value={'screenshotCapturedDuringSteady': True}) as capacity, \
                 patch.object(PERF, 'rollout', side_effect=AssertionError('Rollouts must not repeat')):
                PERF.main()
            self.assertEqual(ctx.meta['phase'], 'capacity')
            self.assertEqual(ctx.meta['status'], 'passed')
            self.assertNotIn('rollouts', ctx.meta)
            monitor.assert_called_once_with(ctx);capacity.assert_called_once_with(ctx)
            self.assertEqual(ctx.wait_apps.call_count, 2)
            ctx.wait_apps.assert_any_call('recovered-apps', idle=True, timeout=480)
            ctx.wait_apps.assert_any_call('recovered-after-ingress', idle=True, timeout=120)
            ingress.assert_called_once_with(ctx)
            ctx.finish.assert_called_once_with(None)

    def test_all_five_durations_are_retained_and_a_miss_cannot_hide_behind_the_median(self):
        result = PERF.timing_summary([trial(d) for d in [20, 30, 45, 95, 25]])
        self.assertEqual(result['everyDurationSeconds'], [20, 30, 45, 95, 25])
        self.assertEqual(result['medianSeconds'], 30);self.assertEqual(result['maxSeconds'], 95)
        self.assertFalse(result['allUnder90Seconds'])
        self.assertFalse(PERF.timing_summary([trial(clean=False)] + [trial()] * 4)['allAvailabilityGoalsMet'])

    def test_late_observer_clock_steps_and_fabricated_durations_are_rejected(self):
        for change in [lambda t: t.update(observerStartedAt=t['deploymentCommitAt']),
                       lambda t: t.update(wallMinusMonotonicSeconds=2),
                       lambda t: t.update(deploymentCommitToObservedReadySeconds=29),
                       lambda t: t.update(evidenceComplete=False)]:
            trials = [trial() for _ in range(5)];change(trials[0])
            with self.assertRaises(RuntimeError):PERF.timing_summary(trials)
        with self.assertRaises(RuntimeError):PERF.timing_summary([trial()] * 4)

    def test_correct_completed_rollout_passes_its_finite_availability_goal(self):
        result = PERF.rollout_summary(summary())
        self.assertTrue(result['evidenceComplete'] and result['availabilityGoalMet'])
        self.assertEqual(result['businessRequests'], 4500)
        self.assertEqual(PERF.rollout_summary(summary(successes=4501))['boundaryExtraIteration'], 1)
        with self.assertRaises(RuntimeError):PERF.rollout_summary(summary(successes=4499))

    def test_valid_failures_and_drops_are_retained_as_missed_goals(self):
        for data in [summary(successes=4490, failures=10), summary(successes=4430, drops=70)]:
            result = PERF.rollout_summary(data)
            self.assertTrue(result['evidenceComplete']);self.assertFalse(result['availabilityGoalMet'])
        self.assertEqual(PERF.rollout_summary(summary(successes=4430, drops=70))['droppedIterations'], 70)

    def test_short_missing_or_inconsistent_rollout_evidence_cannot_be_a_valid_miss(self):
        for mutation in [lambda d: d['state'].update(testRunDurationMs=1000),
                         lambda d: d['metrics']['business_requests']['values'].update(count=4400),
                         lambda d: d['metrics']['http_reqs']['values'].update(count=4500),
                         lambda d: d['metrics']['business_successes']['values'].update(count=float('nan'))]:
            data = summary();mutation(data)
            with self.assertRaises(RuntimeError):PERF.rollout_summary(data)


class PerformanceInputTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.checkout = Path(folder.name).resolve()
        self.git('init', '-q')
        self.write('go.mod', 'module example.invalid/helmsman\n')
        self.write('.dockerignore', '.git\n')
        self.write('containers/base-images.json', '{}\n')
        for name in PERF.RUNTIME.OBSERVE.SERVICES:
            self.write(f'services/{name}/Dockerfile', 'FROM scratch\n')
        self.write('services/gateway/main.go', 'package main\n')
        self.source = self.commit()
        self.publish_receipts()

    def write(self, relative, data):
        path = self.checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.checkout), '-c', 'user.name=Helmsman Test',
                                        '-c', 'user.email=test@example.invalid', '-c', 'commit.gpgsign=false',
                                        '-c', 'core.hooksPath=/dev/null', *args], text=True).strip()

    def commit(self):
        self.git('add', '.')
        self.git('commit', '-qm', 'Candidate fixture')
        return self.git('rev-parse', 'HEAD')

    def publish_receipts(self):
        fingerprint = PERF.RUNTIME.UPDATE.build_inputs(self.checkout)['fingerprint']
        digest = 'sha256:' + 'a' * 64
        for name in PERF.RUNTIME.OBSERVE.SERVICES:
            repository = 'ghcr.io/amovingman/helmsman-' + name
            self.write(f'deploy/{name}/image-amd64.json', json.dumps({'image': {
                'repository': repository, 'digest': digest, 'tag': ''}}))
            self.write(f'deploy/{name}/release-amd64.json', json.dumps({
                'schemaVersion': 1, 'service': name, 'platform': 'linux/amd64',
                'reference': repository + '@' + digest, 'configDigest': digest,
                'sourceGitSha': self.source, 'sourceFingerprint': fingerprint, 'verificationManifestSha256': 'b' * 64}))
        self.commit()

    def audit(self):
        return subprocess.run([sys.executable, str(ROOT / 'scripts/run-performance.py'), '--check-inputs',
                               str(self.checkout)], text=True, capture_output=True, timeout=15)

    def test_passes_on_equivalent_build_inputs_after_reference_and_test_only_commits(self):
        self.write('services/gateway/main_test.go', 'package main\n')
        revision = self.commit()
        result = self.audit()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['status'], 'passed')
        self.assertEqual(report['checkoutGitSha'], revision)
        self.assertEqual(report['staleServices'], [])
        self.assertEqual({image['sourceGitSha'] for image in report['images'].values()}, {self.source})

    def test_fails_when_a_production_change_leaves_any_receipt_stale(self):
        stale = (self.checkout / 'deploy/gateway/release-amd64.json').read_text()
        self.write('services/gateway/main.go', 'package main\nfunc main() {}\n')
        self.source = self.commit()
        self.publish_receipts()
        self.write('deploy/gateway/release-amd64.json', stale)
        self.commit()
        result = self.audit()
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['staleServices'], ['gateway'])

    def test_rejects_a_dirty_candidate_or_an_inconsistent_receipt(self):
        self.write('services/gateway/main.go', 'package gateway\n')
        result = self.audit()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Clean candidate checkout required', result.stderr)
        self.git('restore', 'services/gateway/main.go')
        self.write('deploy/gateway/image-amd64.json', '{"image": {}}')
        self.commit()
        result = self.audit()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Invalid or inconsistent committed image receipt: gateway', result.stderr)


if __name__ == '__main__':unittest.main()
