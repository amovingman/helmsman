"""Behavioral guards for native monitoring ownership, evidence and cleanup."""
import copy
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('monitoring_checks_test', ROOT / 'scripts/check-monitoring.py')
CHECK = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(CHECK)
RUNTIME = CHECK.RUNTIME


class MonitoringRuntimeTests(unittest.TestCase):
    def test_private_image_metadata_is_available_to_validator_without_entering_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = RUNTIME.Runtime(Path(folder))
            raw = '{"status":{"id":"known-config"},"info":{"Env":["PRIVATE=not-a-registered-fixture-secret"]}}'
            with patch.object(RUNTIME.subprocess, 'run', return_value=subprocess.CompletedProcess(['crictl'], 0, raw, '')):
                returned = ctx.run(['crictl', 'inspecti', 'expected-image'], 'node-image', private=True)
            self.assertEqual(returned, raw)
            self.assertNotIn('not-a-registered-fixture-secret', (Path(folder) / 'node-image.txt').read_text())
            self.assertNotIn('not-a-registered-fixture-secret', json.dumps(ctx.commands))

    def test_failure_diagnostics_capture_ingress_routing_in_the_right_namespaces_before_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder);ctx = RUNTIME.Runtime(output);ctx.owner = {'engineId': 'owned-engine', 'nodeId': 'owned-node'}
            ctx.env.update(DEMO_PASSWORD='private-demo-password', GHCR_TOKEN='private-registry-token')
            events = []
            def command(args, **kwargs):
                self.assertEqual(kwargs['timeout'], 5)
                if args[0] == 'docker':
                    events.append(('identity', args))
                    return subprocess.CompletedProcess(args, 0, 'owned-engine' if args[1] == 'info' else 'owned-node', '')
                events.append(('diagnostic', args))
                return subprocess.CompletedProcess(args, 0, 'private-demo-password private-registry-token', '')
            process, log = Mock(), io.StringIO()
            process.terminate.side_effect = lambda: events.append(('cleanup', None))
            ctx.forwards = [(process, log)]
            with patch.object(RUNTIME.subprocess, 'run', side_effect=command):
                ctx.finish(RuntimeError('strict final business failed'))
            commands = [value for event, value in events if event == 'diagnostic']
            self.assertEqual(events[-1][0], 'cleanup')
            self.assertTrue(log.closed)
            self.assertTrue(commands)
            for args in commands:
                self.assertEqual(args[0], 'kubectl')
                self.assertIn('--kubeconfig', args);self.assertIn('--request-timeout=4s', args)
                self.assertFalse(any(arg in {'apply', 'delete', 'secrets', 'secret'} for arg in args))
                if '-o' in args:self.assertTrue(args[args.index('-o') + 1].startswith('custom-columns='))
            def find(namespace, *parts):
                return [args for args in commands if args[args.index('-n') + 1] == namespace and all(part in args for part in parts)]
            self.assertEqual(len(find('helmsman-platform', 'get', 'deployment/traefik')), 1)
            pods = find('helmsman-platform', 'get', 'pods')
            self.assertEqual(len(pods), 1)
            self.assertIn('lastState.terminated.reason', ' '.join(pods[0]))
            self.assertIn('containerStatuses[*].ready', ' '.join(pods[0]))
            for namespace, name in [('helmsman-platform', 'traefik'), ('helmsman', 'gateway')]:
                self.assertEqual(len(find(namespace, 'get', 'service/' + name)), 1)
                self.assertEqual(len(find(namespace, 'get', 'endpointslices', 'kubernetes.io/service-name=' + name)), 1)
            logs = find('helmsman-platform', 'logs', 'deployment/traefik')
            self.assertEqual(len(logs), 2)
            self.assertEqual(sum('--previous=true' in args for args in logs), 1)
            self.assertTrue(all('--tail=80' in args and '--timestamps=true' in args and '--all-pods=true' in args for args in logs))
            raw = ''.join(p.read_text() for p in output.iterdir())
            self.assertNotIn('private-demo-password', raw);self.assertNotIn('private-registry-token', raw)
            self.assertIn('[REDACTED]', raw)
            self.assertEqual(json.loads((output / 'result.json').read_text())['error'], 'strict final business failed')
            self.assertTrue(all(record['exitCode'] == 0 for record in ctx.commands))

    def test_diagnostic_failure_preserves_the_original_error_and_continues_other_diagnostics(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = RUNTIME.Runtime(Path(folder));ctx.owner = {'engineId': 'owned-engine', 'nodeId': 'owned-node'}
            def command(args, **kwargs):
                if args[0] == 'docker':return subprocess.CompletedProcess(args, 0, 'owned-engine' if args[1] == 'info' else 'owned-node', '')
                failed = '--previous=true' in args
                return subprocess.CompletedProcess(args, 1 if failed else 0, '', 'no previous container' if failed else '')
            with patch.object(RUNTIME.subprocess, 'run', side_effect=command) as run:
                ctx.finish(RuntimeError('original failure'))
            self.assertGreater(run.call_count, 5)
            self.assertEqual(ctx.meta['error'], 'original failure')
            self.assertEqual(ctx.meta['status'], 'failed')
            self.assertTrue(any(record['exitCode'] == 1 for record in ctx.commands))
            self.assertTrue(ctx.meta['diagnosticFailures'])
            self.assertTrue((Path(folder) / 'diagnostic-traefik-previous.txt').exists())
            self.assertTrue((Path(folder) / 'diagnostic-gateway-endpointslices.txt').exists())

    def test_changed_cluster_owner_prevents_all_diagnostic_reads(self):
        for identities in [('unrelated-engine',), ('owned-engine', 'unrelated-node')]:
            with self.subTest(identities=identities), tempfile.TemporaryDirectory() as folder:
                ctx = RUNTIME.Runtime(Path(folder));ctx.owner = {'engineId': 'owned-engine', 'nodeId': 'owned-node'}
                with patch.object(ctx, 'run', side_effect=identities) as run:
                    ctx.finish(RuntimeError('original failure'))
                self.assertTrue(all(call.args[0][0] == 'docker' and call.args[-1] == 5 for call in run.call_args_list))
                self.assertEqual(run.call_count, len(identities))
                self.assertEqual(ctx.meta['error'], 'original failure')
                self.assertIn('ownership changed', ctx.meta['diagnosticError'])

    def test_owner_change_during_diagnostics_stops_subsequent_reads(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = RUNTIME.Runtime(Path(folder));ctx.owner = {'engineId': 'owned-engine', 'nodeId': 'owned-node'}
            with patch.object(ctx, 'run', side_effect=['owned-engine', 'owned-node', 'safe-read', 'unrelated-engine']) as run:
                ctx.finish(RuntimeError('original failure'))
            self.assertEqual(sum(call.args[0][0] == 'kubectl' for call in run.call_args_list), 1)
            self.assertEqual(run.call_count, 4)
            self.assertEqual(ctx.meta['error'], 'original failure')
            self.assertIn('ownership changed', ctx.meta['diagnosticError'])

    def test_timed_out_identity_query_stops_diagnostics_and_preserves_original_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = RUNTIME.Runtime(Path(folder));ctx.owner = {'engineId': 'owned-engine', 'nodeId': 'owned-node'}
            ctx.env['DEMO_PASSWORD'] = 'private-timeout-output'
            error = subprocess.TimeoutExpired(['docker', 'info'], 5, output=b'private-timeout-output')
            with patch.object(RUNTIME.subprocess, 'run', side_effect=error) as run:
                ctx.finish(RuntimeError('original failure'))
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs['timeout'], 5)
            self.assertEqual(ctx.meta['error'], 'original failure')
            self.assertTrue(ctx.commands[0]['timedOut'])
            self.assertTrue(ctx.meta['diagnosticError'])
            raw = ''.join(p.read_text() for p in Path(folder).iterdir())
            self.assertNotIn('private-timeout-output', raw)

    def targets(self):
        pods, targets = {}, []
        for i, name in enumerate(['gateway', 'gateway', 'auth', 'users', 'orders', 'inventory', 'notifications']):
            pod = name + '-' + str(i);ip = '10.0.0.' + str(i + 1)
            pods[pod] = {'service': name, 'ip': ip}
            targets.append({'labels': {'job': 'helmsman-services', 'service': name, 'pod': pod, 'namespace': 'helmsman'},
                            'health': 'up', 'lastError': '', 'scrapeUrl': 'http://' + ip + ':8080/metrics'})
        return {'data': {'activeTargets': targets}}, pods

    def test_all_six_services_and_every_ready_pod_are_bound_to_the_actual_scrape_address(self):
        data, pods = self.targets();self.assertEqual(len(CHECK.validate_targets(data, pods)), 7)
        for mutation in [lambda d: d['data']['activeTargets'].pop(),
                         lambda d: d['data']['activeTargets'][0].update(health='down'),
                         lambda d: d['data']['activeTargets'][0].update(scrapeUrl='http://10.0.0.99:8080/metrics'),
                         lambda d: d['data']['activeTargets'][0]['labels'].update(service='orders')]:
            changed = copy.deepcopy(data);mutation(changed)
            with self.assertRaises(RuntimeError):CHECK.validate_targets(changed, pods)

    def test_invalid_or_unbounded_counter_series_cannot_prove_known_business_traffic(self):
        self.assertEqual(CHECK.service_counts([]), {n: 0 for n in CHECK.SERVICES})
        for service, value in [('gateway', 'NaN'), ('gateway', '-1'), ('unknown', '1')]:
            with self.assertRaises(RuntimeError):CHECK.service_counts([{'metric': {'service': service}, 'value': [1, value]}])

    def test_constant_probe_accepts_one_real_endpoint_sample_but_preserves_strict_failures_and_duration(self):
        metrics = {name: {'values': {'count': value}} for name, value in
                   [('business_requests', 9001), ('business_successes', 9001), ('iterations', 9001),
                    ('business_failures', 0), ('request_timeouts', 0), ('dropped_iterations', 0)]}
        metrics.update(checks={'values': {'passes': 9001, 'fails': 0, 'rate': 1}},
                       http_req_failed={'values': {'rate': 0}}, **{'http_req_duration{workload:order-read}': {'values': {'p(99)': 15}}})
        data = {'metrics': metrics, 'state': {'testRunDurationMs': 360013}}
        self.assertEqual(CHECK.alert_traffic_evidence(data)['boundaryExtraIteration'], 1)
        for change in [lambda d: d['metrics']['dropped_iterations']['values'].update(count=1),
                       lambda d: d['metrics']['business_requests']['values'].update(count=9002),
                       lambda d: d['state'].update(testRunDurationMs=1000)]:
            invalid = copy.deepcopy(data);change(invalid)
            with self.assertRaises((RuntimeError, CHECK.RUNTIME.SCALING.ROLLOUT.RolloutError)):CHECK.alert_traffic_evidence(invalid)

    def test_untrusted_ref_is_rejected_before_any_subprocess(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = RUNTIME.Runtime(Path(folder));ctx.env['GITHUB_REF'] = 'refs/pull/3/merge'
            with patch.object(ctx, 'run') as run:
                with self.assertRaises(RuntimeError):ctx.open()
                run.assert_not_called()

    def test_dashboard_queries_compare_real_numeric_values_at_the_same_explicit_timestamp(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder);path = root / 'deploy/platform/monitoring/dashboards/helmsman-overview.json'
            path.parent.mkdir(parents=True)
            dashboard = {'uid': 'helmsman-overview', 'panels': [{'id': 1, 'title': 'Requests',
                         'fieldConfig': {'defaults': {'unit': 'reqps'}}, 'targets': [{'refId': 'A', 'expr': 'sum(up)'}]}]}
            path.write_text(json.dumps(dashboard))
            source = {'type': 'prometheus', 'url': 'http://prometheus:9090', 'readOnly': True}
            frame = {'schema': {'fields': [{'type': 'number'}]}, 'data': {'values': [[5]]}}
            response = {'results': {'A': {'status': 200, 'frames': [frame]}}}
            ctx = Mock();ctx.grafana_url = 'http://owned-monitoring';ctx.http.side_effect = [{'dashboard': dashboard, 'meta': {'provisioned': True}}, source, response]
            ctx.query.return_value = [{'metric': {}, 'value': [1700000000, '5']}]
            with patch.object(CHECK, 'ROOT', root), patch.object(CHECK.time, 'time', return_value=1700000000):
                self.assertEqual(len(CHECK.grafana_queries(ctx, 'proof')), 1)
            ctx.query.assert_called_once_with('sum(up)', at=1700000000)
            self.assertEqual(ctx.http.call_args.kwargs['data']['to'], '1700000000000')
            ctx.http.side_effect = [{'dashboard': dashboard, 'meta': {'provisioned': True}}, source, response]
            ctx.query.return_value = [{'metric': {}, 'value': [1700000000, '6']}]
            with patch.object(CHECK, 'ROOT', root), self.assertRaisesRegex(RuntimeError, 'differ'):
                CHECK.grafana_queries(ctx, 'bad-proof')
            frame['schema']['fields'][0]['labels'] = {'service': 'gateway'}
            ctx.http.side_effect = [{'dashboard': dashboard, 'meta': {'provisioned': True}}, source, response]
            ctx.query.return_value = [{'metric': {'service': 'orders'}, 'value': [1700000000, '5']}]
            with patch.object(CHECK, 'ROOT', root), self.assertRaisesRegex(RuntimeError, 'labels/values'):
                CHECK.grafana_queries(ctx, 'wrong-series')

    def test_namespace_bootstrap_preserves_committed_restricted_policy_and_private_admin_secret(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = RUNTIME.Runtime(Path(folder));ctx.owner = {'runId': 'owned-test'};created = []
            namespace = {}
            def kube(*args, **kwargs):
                if args[0] == 'get':return ''
                value = json.loads(kwargs['data']);created.append((value, kwargs.get('private', False)))
                if value['kind'] == 'Namespace':namespace.update(value)
                return ''
            def get(resource, *args, **kwargs):
                if resource == 'storageclasses':return {'items': [{'metadata': {'name': 'standard'}, 'provisioner': 'rancher.io/local-path'}]}
                return namespace or None
            ctx.runner = Mock();ctx.runner.get.side_effect = get
            documents = {name: RUNTIME.BOOT.yaml_documents(ROOT / 'deploy/platform/monitoring' / name) for name in ('namespace.yaml', 'argocd.yaml')}
            with patch.object(RUNTIME.BOOT.LOCAL, 'kube', side_effect=kube), patch.object(ctx, 'run'), \
                 patch.object(RUNTIME.BOOT, 'yaml_documents', side_effect=lambda p: copy.deepcopy(documents[p.name])), \
                 patch.object(ctx, 'wait_platform'), patch.object(ctx, 'poll'), patch.object(RUNTIME.subprocess, 'Popen'):
                ctx.install_monitoring();ctx.finish()
            labels = namespace['metadata']['labels']
            self.assertEqual(labels['pod-security.kubernetes.io/enforce'], 'restricted')
            self.assertEqual(labels['pod-security.kubernetes.io/enforce-version'], 'v1.36')
            self.assertEqual(labels['helmsman.dev/local-owner'], 'owned-test')
            self.assertTrue(next(private for document, private in created if document['kind'] == 'Secret'))
            bootstrap = next(document for document, private in created if document['kind'] == 'List')
            app = next(d for d in bootstrap['items'] if d['kind'] == 'Application')
            self.assertEqual(app['spec']['source']['repoURL'], RUNTIME.OBSERVE.CLUSTER_REPO)
            self.assertNotIn(ctx.password, ''.join(p.read_text() for p in Path(folder).glob('*.json')))

    def test_timeout_preserves_safe_partial_output_and_failure_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = RUNTIME.Runtime(Path(folder));ctx.env['GHCR_TOKEN'] = 'temporary-sensitive-value'
            error = subprocess.TimeoutExpired(['safe', 'read'], 1, output=b'partial temporary-sensitive-value')
            with patch.object(RUNTIME.subprocess, 'run', side_effect=error):
                with self.assertRaises(RuntimeError) as caught:ctx.run(['safe', 'read'], 'partial', 1)
            ctx.finish(caught.exception)
            self.assertIn('[REDACTED]', (Path(folder) / 'partial.txt').read_text())
            self.assertNotIn('temporary-sensitive-value', ''.join(p.read_text() for p in Path(folder).iterdir()))
            self.assertTrue(json.loads((Path(folder) / 'commands.json').read_text())[0]['timedOut'])

    def test_idle_baseline_waits_for_valid_metrics_and_matching_hpa_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            ctx = RUNTIME.Runtime(Path(folder));ctx.revision = 'a' * 40;ctx.images = {};ctx.runner = Mock()
            apps = [{'metadata': {'name': 'helmsman-' + n}} for n in ('gateway', 'orders')]
            deployments = [{'metadata': {'name': n}, 'spec': {'replicas': m}} for n, m in RUNTIME.SCALING.MINIMA.items()]
            ctx.observe = Mock(return_value=(apps, deployments, []))
            ctx.runner.get.return_value = {'items': [{'metadata': {'name': n}} for n in RUNTIME.SCALING.MINIMA]}
            rows = [{'name': n, 'metricsValid': True, 'replicaIgnored': True, 'fullyReady': True, 'cpuUtilization': 5,
                     'currentReplicas': m, 'desiredReplicas': m} for n, m in RUNTIME.SCALING.MINIMA.items()]
            pending = dict(rows[0], metricsValid=False)
            with patch.object(RUNTIME.VERIFY, 'validate_snapshot'), patch.object(RUNTIME.time, 'sleep'), \
                 patch.object(RUNTIME.SCALING, 'project_hpa', side_effect=[pending, rows[1], *rows]):
                ctx.wait_apps('idle', idle=True)
            self.assertEqual(ctx.observe.call_count, 2)
            self.assertEqual(ctx.last_idle_hpas, rows)

    def test_failed_rule_restoration_still_terminates_traffic_and_preserves_original_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder);path = root / 'deploy/platform/monitoring/rules/helmsman.rules.yaml'
            path.parent.mkdir(parents=True);original = (ROOT / 'deploy/platform/monitoring/rules/helmsman.rules.yaml').read_bytes();path.write_bytes(original)
            ctx = Mock();ctx.repo = root;ctx.output = root;ctx.env = {};ctx.safe.side_effect = str
            ctx.query.return_value = [{'value': [1, '25']}]
            ctx.poll.side_effect = lambda action, *args, **kwargs: action()
            ctx.commit.side_effect = [RuntimeError('probe commit failed'), RuntimeError('restore failed')]
            ctx.write.side_effect = lambda name, data: (root / name).write_text(json.dumps(data))
            process = Mock();process.poll.return_value = None;process.wait.return_value = 0
            with patch.object(CHECK, 'process_start', return_value=123), patch.object(CHECK, 'rules'), \
                 patch.object(CHECK, 'grafana_queries'), patch.object(CHECK.subprocess, 'Popen', return_value=process):
                with self.assertRaisesRegex(RuntimeError, 'restore failed'):CHECK.verify_alerts(ctx)
            process.terminate.assert_called_once();self.assertEqual(path.read_bytes(), original)
            data = json.loads((root / 'alert-verification.json').read_text())
            self.assertEqual(data['probeError'], 'probe commit failed');self.assertEqual(data['restorationOrTrafficError'], 'restore failed')


if __name__ == '__main__':unittest.main()
