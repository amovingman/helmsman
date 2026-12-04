"""Render the shared chart's HPA ownership and CPU scaling contract with Helm."""
import json
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
HELM = str(ROOT / '.tools/platform/bin/helm')
CHART = 'charts/helmsman-service'


def chart(service, *values, action='template'):
    command = [HELM, action]
    command += [service, CHART, '--namespace', 'helmsman'] if action == 'template' else [CHART, '--strict']
    command += ['-f', 'deploy/' + service + '/values.yaml']
    for value in values:
        command += ['--set', value]
    return subprocess.run(command, cwd=ROOT, capture_output=True, text=True)


def render(service, *values):
    result = chart(service, *values)
    if result.returncode:
        raise AssertionError(result.stderr + result.stdout)
    parsed = subprocess.check_output(['ruby', '-ryaml', '-rjson', '-e',
        'puts JSON.generate(YAML.load_stream(STDIN.read))'], input=result.stdout, text=True)
    return {item['kind']: item for item in json.loads(parsed) if item}


class HPAChartTests(unittest.TestCase):
    def test_gateway_hpa_owns_replicas_and_targets_the_same_deployment(self):
        values = ('autoscaling.enabled=true', 'autoscaling.minReplicas=2')
        self.assertEqual(chart('gateway', *values, action='lint').returncode, 0)
        docs = render('gateway', *values)
        deployment, hpa = docs['Deployment'], docs['HorizontalPodAutoscaler']
        self.assertNotIn('replicas', deployment['spec'])
        self.assertEqual(hpa['apiVersion'], 'autoscaling/v2')
        self.assertEqual(hpa['metadata']['name'], deployment['metadata']['name'])
        self.assertEqual(hpa['metadata']['labels'], deployment['metadata']['labels'])
        self.assertEqual(hpa['spec']['scaleTargetRef'], {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'name': 'gateway'})
        self.assertEqual(hpa['spec']['minReplicas'], 2)
        self.assertEqual(hpa['spec']['maxReplicas'], 4)
        self.assertEqual(hpa['spec']['metrics'], [{'type': 'Resource', 'resource': {'name': 'cpu',
            'target': {'type': 'Utilization', 'averageUtilization': 60}}}])
        behavior = hpa['spec']['behavior']
        self.assertEqual(behavior['scaleUp'], {'stabilizationWindowSeconds': 0,
            'policies': [{'type': 'Pods', 'value': 1, 'periodSeconds': 15}]})
        self.assertEqual(behavior['scaleDown'], {'stabilizationWindowSeconds': 60,
            'policies': [{'type': 'Pods', 'value': 1, 'periodSeconds': 30}]})

    def test_orders_configuration_is_independent_of_gateway(self):
        values = ('autoscaling.enabled=true', 'autoscaling.minReplicas=1', 'autoscaling.maxReplicas=3',
                  'autoscaling.targetCPUUtilizationPercentage=75', 'autoscaling.scaleDownStabilizationWindowSeconds=120')
        self.assertEqual(chart('orders', *values, action='lint').returncode, 0)
        docs = render('orders', *values)
        self.assertNotIn('replicas', docs['Deployment']['spec'])
        spec = docs['HorizontalPodAutoscaler']['spec']
        self.assertEqual(spec['scaleTargetRef']['name'], 'orders')
        self.assertEqual((spec['minReplicas'], spec['maxReplicas']), (1, 3))
        self.assertEqual(spec['metrics'][0]['resource']['target']['averageUtilization'], 75)
        self.assertEqual(spec['behavior']['scaleDown']['stabilizationWindowSeconds'], 120)

    def test_disabled_profile_preserves_fixed_replicas_for_all_six_services(self):
        for name in ('gateway', 'orders', 'auth', 'users', 'inventory', 'notifications'):
            with self.subTest(name=name):
                docs = render(name)
                self.assertNotIn('HorizontalPodAutoscaler', docs)
                self.assertEqual(docs['Deployment']['spec']['replicas'], 2 if name == 'gateway' else 1)

    def test_invalid_cpu_scaling_and_replica_bounds_are_refused(self):
        for field, values in {'minReplicas': [0, 21, 1.5], 'maxReplicas': [0, 21],
                              'targetCPUUtilizationPercentage': [0, 101],
                              'scaleDownStabilizationWindowSeconds': [-1, 3601]}.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    result = chart('gateway', 'autoscaling.enabled=true', 'autoscaling.' + field + '=' + str(value))
                    self.assertNotEqual(result.returncode, 0)

    def test_minimum_cannot_exceed_maximum(self):
        result = chart('gateway', 'autoscaling.enabled=true', 'autoscaling.minReplicas=4', 'autoscaling.maxReplicas=2')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('minReplicas', result.stderr)
        self.assertIn('maxReplicas', result.stderr)

    def test_other_fixture_services_cannot_enable_hpa(self):
        for name in ('auth', 'users', 'inventory', 'notifications'):
            with self.subTest(name=name):
                result = chart(name, 'autoscaling.enabled=true')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('gateway', result.stderr)
                self.assertIn('orders', result.stderr)

    def test_autoscaling_shape_rejects_unknown_fields(self):
        self.assertNotEqual(chart('gateway', 'autoscaling.extraField=unexpected').returncode, 0)


if __name__ == '__main__':
    unittest.main()
