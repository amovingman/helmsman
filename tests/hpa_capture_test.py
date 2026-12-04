"""Behavioral guards for accepting measured HPA scale-out and recovery."""
import copy
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('capture_scaling', ROOT / 'scripts/capture-scaling.py')
CAPTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CAPTURE)


def sample(phase, scaled=False, revision='a' * 40):
    values = []
    for name, minimum in CAPTURE.MINIMA.items():
        desired = minimum + 1 if scaled else minimum
        values.append({'name': name, 'min': minimum, 'max': 4, 'targetCPU': 60, 'cpuUtilization': 90 if scaled else 1,
                       'currentReplicas': desired, 'desiredReplicas': desired, 'deploymentReplicas': desired,
                       'readyReplicas': desired, 'fullyReady': True, 'metricsValid': True, 'replicaIgnored': True})
    return {'phase': phase, 'at': '2026-11-26T22:00:00Z', 'appsReady': True, 'gitSha': revision,
            'hpas': values, 'events': [{'service': name, 'reason': 'SuccessfulRescale', 'newReplicas': CAPTURE.MINIMA[name] + 1, 'duringLoad': True} for name in CAPTURE.MINIMA] if scaled else []}


class ScalingCaptureTests(unittest.TestCase):
    def setUp(self):
        self.history = [sample('baseline'), sample('hold', True, 'b' * 40), sample('recovery', revision='b' * 40)]

    def test_resources_absent_before_argocd_first_sync_are_an_empty_collection(self):
        runner = Mock()
        for response in [None, {'items': []}]:
            runner.get.return_value = response
            self.assertEqual(CAPTURE.list_items(runner, 'hpa'), [])
        runner.get.return_value = {'items': [{'metadata': {'name': 'gateway'}}]}
        self.assertEqual(len(CAPTURE.list_items(runner, 'hpa')), 1)
        runner.get.return_value = {'items': 'bad-shape'}
        with self.assertRaises(RuntimeError):CAPTURE.list_items(runner, 'hpa')

    def test_two_real_ready_scaleouts_reconciliation_and_recovery_are_required(self):
        result = CAPTURE.analyze_history(self.history, 'b' * 40)
        self.assertEqual(set(result), {'gateway', 'orders'})
        self.assertEqual(result['gateway']['peakReadyReplicas'], 3)
        self.assertEqual(result['orders']['peakReadyReplicas'], 2)

    def test_new_hpa_null_metrics_and_pending_application_policy_remain_unready(self):
        hpa = {'metadata': {'name': 'orders'}, 'spec': {'minReplicas': 1, 'maxReplicas': 4,
               'scaleTargetRef': {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'name': 'orders'},
               'metrics': [{'resource': {'target': {'averageUtilization': 60}}}]},
               'status': {'currentMetrics': None, 'conditions': None}}
        deployment = {'spec': {'template': {'spec': {'containers': [{'resources': {'requests': {'cpu': '20m'}}}]}}}}
        for status in [None, {}, hpa['status']]:
            pending = dict(hpa, status=status)
            with patch.object(CAPTURE.OBSERVE, 'deployment_ready', return_value=False):
                record = CAPTURE.project_hpa(pending, deployment, {'spec': {'ignoreDifferences': None}})
            self.assertFalse(record['metricsValid'])
            self.assertFalse(record['replicaIgnored'])
            self.assertIsNone(record['cpuUtilization'])

    def test_desired_only_without_ready_pods_is_not_scaling_proof(self):
        self.history[1]['hpas'][0].update(readyReplicas=2, fullyReady=False)
        with self.assertRaises(RuntimeError):
            CAPTURE.analyze_history(self.history, 'b' * 40)

    def test_missing_cpu_recovery_reconciliation_or_controller_event_fails(self):
        for change in [lambda x: x[1]['hpas'][0].update(metricsValid=False),
                       lambda x: x[2]['hpas'][1].update(deploymentReplicas=2),
                       lambda x: x[1].update(appsReady=False),
                       lambda x: x[1].update(gitSha='a' * 40),
                       lambda x: x[1].update(events=[])]:
            history = copy.deepcopy(self.history);change(history)
            with self.assertRaises(RuntimeError):
                CAPTURE.analyze_history(history, 'b' * 40)

    def test_repeated_resets_while_hpa_requests_scaled_replicas_fail(self):
        reset = sample('hold', True, 'b' * 40)
        reset['hpas'][0].update(deploymentReplicas=2)
        self.history[2:2] = [reset, copy.deepcopy(reset)]
        with self.assertRaises(RuntimeError):
            CAPTURE.analyze_history(self.history, 'b' * 40)

    def test_recovery_waits_for_draining_predecessors_after_hpa_reaches_minima(self):
        record = sample('recovery', revision='b' * 40)
        with patch.object(CAPTURE.VERIFY, 'validate_snapshot', side_effect=CAPTURE.OBSERVE.GitOpsError('terminating predecessors')):
            self.assertFalse(CAPTURE.recovered_snapshot(record, ([], [], []), {}, 'b' * 40))
        with patch.object(CAPTURE.VERIFY, 'validate_snapshot'):
            self.assertTrue(CAPTURE.recovered_snapshot(record, ([], [], []), {}, 'b' * 40))

    def test_cpu_demand_and_new_controller_upsize_must_occur_during_load(self):
        for mutation in [lambda h: h[1]['hpas'][0].update(cpuUtilization=1),
                         lambda h: h[1]['events'][0].update(duringLoad=False),
                         lambda h: h[1]['events'][0].update(newReplicas=2)]:
            history = copy.deepcopy(self.history);mutation(history)
            with self.assertRaises(RuntimeError):CAPTURE.analyze_history(history, 'b' * 40)

    def test_short_or_incomplete_schedule_is_rejected_before_business_validation(self):
        valid = {'metrics': {'business_requests': {'values': {'count': 64350}}},
                 'state': {'testRunDurationMs': 271000}}
        with patch.object(CAPTURE.ROLLOUT, 'validate_summary', return_value={'passed': True}):
            self.assertEqual(CAPTURE.scaling_summary(valid)['passed'], True)
        for data in [dict(valid, state={'testRunDurationMs': 270000}),
                     dict(valid, metrics={'business_requests': {'values': {'count': 100}}})]:
            with self.assertRaises(RuntimeError):CAPTURE.scaling_summary(data)


if __name__ == '__main__':
    unittest.main()
