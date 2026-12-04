"""Dashboard contracts and real PromQL edge cases (opt in Docker with PROMTOOL_DOCKER_CONTEXT).

PROMTOOL may name a local executable. No dependency downloads occur unless the
caller explicitly selects the Docker runner, which uses the pinned project image.
Fixtures are temporary; production rule thresholds and files are never changed.
"""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tarfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / 'deploy/platform/monitoring/dashboards/helmsman-overview.json'
RULES = ROOT / 'deploy/platform/monitoring/rules/helmsman.rules.yaml'
PROMETHEUS_IMAGE = 'quay.io/prometheus/prometheus:v3.16.0@sha256:9332054523223e2ddc18d8101799d54a4a8d823b030c53216f063a6c117773cd'
BOUNDS = ['0.005', '0.01', '0.025', '0.05', '0.1', '0.25', '0.5', '1', '2.5', '5', '10', '+Inf']


def read_rules():
    return json.loads(subprocess.check_output(['ruby', '-ryaml', '-rjson', '-e',
        'puts JSON.generate(YAML.load_file(ARGV[0]))', str(RULES)], text=True))


def series(metric, values, service='gateway', route='/api/orders/{id}', **labels):
    labels = dict(job='helmsman-services', namespace='helmsman', service=service,
                  method='GET', route=route, **labels)
    return {'series': metric + '{' + ','.join(f'{k}="{v}"' for k, v in labels.items()) + '}', 'values': values}


def traffic(increment=120, error_increment=None, service='gateway', route='/api/orders/{id}'):
    result = [series('http_requests_total', f'0+{increment}x30', service, route, status_class='2xx')]
    if error_increment is not None:
        result.append(series('http_requests_total', f'0+{error_increment}x30', service, route, status_class='5xx'))
    return result


def histogram(increment=120, slow=False, service='gateway', route='/api/orders/{id}'):
    result = [series('http_request_duration_seconds_count', f'0+{increment}x30', service, route, status_class='2xx')]
    threshold = 0.5 if slow else 0.1
    for bound in BOUNDS:
        value = increment if float(bound) >= threshold else 0
        result.append(series('http_request_duration_seconds_bucket', f'0+{value}x30', service, route, status_class='2xx', le=bound))
    return result


class MonitoringDashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dashboard = json.loads(DASHBOARD.read_text())
        cls.rules = read_rules()['groups'][0]['rules']

    def test_dashboard_queries_have_explicit_units_scope_and_windows(self):
        d = self.dashboard
        self.assertEqual(d['uid'], 'helmsman-overview')
        self.assertFalse(d['editable'])
        var = d['templating']['list'][0]
        self.assertEqual(var['name'], 'service')
        self.assertTrue(var['multi'] and var['includeAll'])
        self.assertEqual(set(var['allValue'].split('|')), {'gateway', 'auth', 'users', 'orders', 'inventory', 'notifications'})
        self.assertEqual([p['fieldConfig']['defaults']['unit'] for p in d['panels']], ['reqps', 'percentunit', 's', 'short', 'short', 'short'])
        for panel in d['panels']:
            self.assertEqual(panel['datasource']['uid'], 'helmsman-prometheus')
            self.assertTrue(panel['description'])
            for target in panel['targets']:
                self.assertIn('namespace="helmsman"', target['expr'])
                if panel['id'] <= 3:
                    self.assertIn('[5m]', target['expr'])
                    self.assertIn('route!~"/healthz|/readyz|/metrics"', target['expr'])
                    self.assertIn('service=~"$service"', target['expr'])
        pod_panel = d['panels'][3]
        self.assertIn('namespace total', pod_panel['title'])
        self.assertIn('kube_pod_status_ready', pod_panel['targets'][0]['expr'])
        self.assertNotIn('$service', pod_panel['targets'][0]['expr'])
        self.assertEqual(len(d['panels'][5]['targets']), 4)

    def test_alert_policy_and_runbook_links_are_actionable(self):
        self.assertEqual(len(self.rules), 2)
        for rule, name in zip(self.rules, ['high-errors', 'high-latency']):
            self.assertEqual(rule['for'], '5m')
            self.assertEqual(rule['labels']['severity'], 'page')
            self.assertIn('service="gateway"', rule['expr'])
            self.assertIn('>= 1', rule['expr'])
            self.assertTrue(rule['annotations']['runbook_url'].endswith('/docs/runbooks/' + name + '.md'))
            runbook = ROOT / 'docs/runbooks' / (name + '.md')
            self.assertTrue(runbook.is_file())
            self.assertIn('Escalate', runbook.read_text())
            self.assertTrue((runbook.parent / 'gitops.md').is_file())

    def run_promtool(self, tests):
        binary = os.environ.get('PROMTOOL')
        context = os.environ.get('PROMTOOL_DOCKER_CONTEXT')
        if not binary and not context:binary = shutil.which('promtool')
        if not binary and not context:
            self.skipTest('promtool unavailable; set PROMTOOL or PROMTOOL_DOCKER_CONTEXT for real PromQL verification')
        with tempfile.TemporaryDirectory(prefix='helmsman-promql-') as directory:
            directory = Path(directory)
            (directory / 'helmsman.rules.yaml').write_bytes(RULES.read_bytes())
            for case in tests:
                case.setdefault('interval', '1m')
            fixture = {'rule_files': ['helmsman.rules.yaml'], 'evaluation_interval': '15s', 'fuzzy_compare': True, 'tests': tests}
            (directory / 'test.json').write_text(json.dumps(fixture))
            if binary:
                for command in [('check', 'rules', 'helmsman.rules.yaml'), ('test', 'rules', 'test.json')]:
                    result = subprocess.run([binary] + list(command), cwd=directory, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            else:
                # Stream fixtures so remote/Colima engines do not depend on host bind mounts.
                archive = io.BytesIO()
                with tarfile.open(fileobj=archive, mode='w') as bundle:
                    for name in ('helmsman.rules.yaml', 'test.json'):
                        bundle.add(directory / name, arcname=name)
                runner = ['docker', '--context', context, 'run', '--rm', '-i', '--entrypoint', '/bin/sh',
                          PROMETHEUS_IMAGE, '-c', 'mkdir -p /tmp/fixtures && cd /tmp/fixtures && '
                          'tar -xf - && /bin/promtool check rules helmsman.rules.yaml && /bin/promtool test rules test.json']
                result = subprocess.run(runner, input=archive.getvalue(), capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout.decode() + result.stderr.decode())

    def alert_checks(self, at, firing=()):
        return [{'eval_time': at, 'alertname': rule['alert'], 'exp_alerts':
                 [{'exp_labels': dict(rule['labels'], service='gateway'), 'exp_annotations': rule['annotations']}]
                 if index in firing else []} for index, rule in enumerate(self.rules)]

    def dashboard_checks(self, error, latency, at='10m'):
        def check(index, value):
            return {'expr': self.dashboard['panels'][index]['targets'][0]['expr'].replace('$service', 'gateway'),
                    'eval_time': at, 'exp_samples': [] if value is None else [{'labels': '{service="gateway"}', 'value': value}]}
        return [check(1, error), check(2, latency)]

    def test_real_promql_idle_absent_errors_and_no_data(self):
        cases = [
            {'name': 'healthy-without-any-5xx-series', 'input_series': traffic() + histogram(),
             'promql_expr_test': self.dashboard_checks(0, 0.0995), 'alert_rule_test': self.alert_checks('10m')},
            {'name': 'existing-idle-counters-are-finite-zero', 'input_series': traffic(0) + histogram(0),
             'promql_expr_test': self.dashboard_checks(0, 0), 'alert_rule_test': self.alert_checks('10m')},
            {'name': 'absent-is-not-invented-as-healthy', 'input_series': [],
             'promql_expr_test': self.dashboard_checks(None, None), 'alert_rule_test': self.alert_checks('10m')},
        ]
        self.run_promtool(cases)

    def test_real_promql_replica_panels_and_cross_replica_request_sum(self):
        inputs = [series('http_requests_total', '0+60x30', status_class='2xx', pod='gateway-a'),
                  series('http_requests_total', '0+120x30', status_class='2xx', pod='gateway-b')]
        checks = [{'expr': self.dashboard['panels'][0]['targets'][0]['expr'].replace('$service', 'gateway'),
                   'eval_time': '10m', 'exp_samples': [{'labels': '{service="gateway"}', 'value': 3}]}]
        for pod, namespace, ready in [('gateway-a', 'helmsman', 1), ('orders-b', 'helmsman', 0), ('platform-c', 'helmsman-monitoring', 1)]:
            inputs.append({'series': f'kube_pod_status_ready{{job="kube-state-metrics",namespace="{namespace}",pod="{pod}",condition="true"}}', 'values': f'{ready}x30'})
        checks.append({'expr': self.dashboard['panels'][3]['targets'][0]['expr'], 'eval_time': '10m',
                       'exp_samples': [{'labels': '{}', 'value': 1}]})
        values = {'kube_deployment_spec_replicas': 3, 'kube_deployment_status_replicas_ready': 2,
                  'kube_horizontalpodautoscaler_status_current_replicas': 2,
                  'kube_horizontalpodautoscaler_status_desired_replicas': 3,
                  'kube_horizontalpodautoscaler_spec_min_replicas': 2,
                  'kube_horizontalpodautoscaler_spec_max_replicas': 4}
        for panel in self.dashboard['panels'][4:]:
            for target in panel['targets']:
                metric = target['expr'].split('{')[0]
                label = 'deployment' if metric.startswith('kube_deployment_') else 'horizontalpodautoscaler'
                labels = f'job="kube-state-metrics",namespace="helmsman",{label}="gateway"'
                sample = metric + '{' + labels + '}'
                inputs.append({'series': sample, 'values': f'{values[metric]}x30'})
                inputs.append({'series': metric + '{' + labels.replace('"gateway"', '"orders"') + '}', 'values': '9x30'})
                checks.append({'expr': target['expr'].replace('$service', 'gateway'), 'eval_time': '10m',
                               'exp_samples': [{'labels': sample, 'value': values[metric]}]})
        self.run_promtool([{'name': 'real-replica-labels-and-service-selection', 'input_series': inputs, 'promql_expr_test': checks}])

    def test_real_promql_pending_firing_and_recovery(self):
        inputs = traffic(117, 3) + histogram(slow=True)
        # Keep counters monotonic, then recover to successful fast business traffic.
        inputs[0]['values'] = '0+117x10 1290+120x19'
        inputs[1]['values'] = '0+3x10 30+0x19'
        for row in inputs[2:]:
            if row['series'].startswith('http_request_duration_seconds_bucket'):
                if any(f'le="{bound}"' in row['series'] for bound in ['0.1', '0.25']):
                    row['values'] = '0+0x10 120+120x19'
        self.run_promtool([{'name': 'sustained-symptoms-then-recovery', 'input_series': inputs,
            'alert_rule_test': self.alert_checks('4m') + self.alert_checks('10m', (0, 1)) + self.alert_checks('20m'),
            'promql_expr_test': self.dashboard_checks(0.025, 0.4975) + self.dashboard_checks(0, 0.0995, '20m')}])

    def test_real_promql_only_errors_minimum_traffic_and_operational_exclusion(self):
        only_errors = [series('http_requests_total', '0+120x30', status_class='5xx')]
        self.run_promtool([
            {'name': 'only-5xx-no-success-series-still-alerts', 'input_series': only_errors,
             'alert_rule_test': self.alert_checks('10m', (0,))},
            {'name': 'slow-and-errorful-under-one-rps-inhibited', 'input_series': traffic(20, 10) + histogram(30, slow=True),
             'alert_rule_test': self.alert_checks('10m')},
            {'name': 'operational-failures-excluded', 'input_series': traffic() + histogram() +
             [series('http_requests_total', '0+120x30', route='/readyz', status_class='5xx')] + histogram(slow=True, route='/metrics'),
             'alert_rule_test': self.alert_checks('10m'), 'promql_expr_test': self.dashboard_checks(0, 0.0995)},
            {'name': 'downstream-symptoms-not-gateway-alerts', 'input_series': traffic(100, 20, service='orders') + histogram(slow=True, service='orders'),
             'alert_rule_test': self.alert_checks('10m')},
        ])


if __name__ == '__main__':
    unittest.main()
