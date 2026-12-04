"""Render the monitoring stack and verify namespace, discovery and security contracts."""
import configparser
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
STACK = ROOT / 'deploy/platform/monitoring'
SERVICES = {'gateway', 'auth', 'users', 'orders', 'inventory', 'notifications'}


def yaml_load(value):
    return json.loads(subprocess.check_output(
        ['ruby', '-ryaml', '-rjson', '-e', 'puts JSON.generate(YAML.load_stream(STDIN.read))'],
        input=value, text=True))


class MonitoringPlatformTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        kubectl = shutil.which('kubectl') or str(ROOT / '.tools/platform/bin/kubectl')
        cls.objects = yaml_load(subprocess.check_output([kubectl, 'kustomize', str(STACK)], text=True))
        cls.index = {(obj['kind'], obj['metadata']['name']): obj for obj in cls.objects}

    def obj(self, kind, name):
        return self.index[(kind, name)]

    def config(self, name, key):
        return self.obj('ConfigMap', name)['data'][key]

    def test_render_owns_only_namespaced_platform_resources(self):
        self.assertEqual(len(self.objects), 21)
        allowed = {'ServiceAccount', 'Role', 'RoleBinding', 'Deployment', 'Service', 'PersistentVolumeClaim', 'ConfigMap'}
        self.assertEqual({o['kind'] for o in self.objects}, allowed)
        for obj in self.objects:
            expected = 'helmsman' if obj['kind'] in {'Role', 'RoleBinding'} else 'helmsman-monitoring'
            self.assertEqual(obj['metadata']['namespace'], expected)
        namespace = yaml_load((STACK / 'namespace.yaml').read_text())[0]
        self.assertEqual(namespace['metadata']['name'], 'helmsman-monitoring')
        self.assertNotIn('Namespace', {o['kind'] for o in self.objects})

    def test_discovery_credentials_have_only_namespaced_read_access(self):
        for name, expected in [('prometheus', {('', 'pods')}), ('kube-state-metrics',
                {('', 'pods'), ('apps', 'deployments'), ('autoscaling', 'horizontalpodautoscalers')})]:
            role = self.obj('Role', name)
            actual = set()
            for rule in role['rules']:
                self.assertEqual(set(rule['verbs']), {'get', 'list', 'watch'})
                self.assertNotIn('resourceNames', rule)
                actual.update((group, resource) for group in rule['apiGroups'] for resource in rule['resources'])
            self.assertEqual(actual, expected)
            binding = self.obj('RoleBinding', name)
            self.assertEqual(binding['subjects'], [{'kind': 'ServiceAccount', 'name': name, 'namespace': 'helmsman-monitoring'}])
            self.assertEqual(binding['roleRef'], {'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'Role', 'name': name})
        self.assertNotIn(('Role', 'grafana'), self.index)

    def test_workloads_pin_images_and_restrict_runtime(self):
        lock = json.loads((STACK / 'image-lock.json').read_text())
        limits = {'prometheus': ('100m', '128Mi', '500m', '512Mi'),
                  'grafana': ('100m', '256Mi', '500m', '768Mi'),
                  'kube-state-metrics': ('25m', '64Mi', '200m', '128Mi')}
        for name, resources in limits.items():
            deployment = self.obj('Deployment', name)
            self.assertEqual(deployment['spec']['replicas'], 1)
            self.assertEqual(deployment['spec']['strategy']['type'], 'Recreate')
            pod = deployment['spec']['template']['spec']
            self.assertEqual(pod['serviceAccountName'], name)
            self.assertEqual(pod['automountServiceAccountToken'], name != 'grafana')
            uid = 472 if name == 'grafana' else 65534
            self.assertEqual(pod['securityContext'], {'runAsNonRoot': True, 'runAsUser': uid, 'runAsGroup': uid,
                                                    'fsGroup': uid, 'seccompProfile': {'type': 'RuntimeDefault'}})
            self.assertEqual(len(pod['containers']), 1)
            c = pod['containers'][0]
            self.assertEqual(c['securityContext'], {'allowPrivilegeEscalation': False,
                            'readOnlyRootFilesystem': True, 'capabilities': {'drop': ['ALL']}})
            self.assertEqual(c['image'], lock['images'][name]['image'])
            self.assertRegex(c['image'], r'@sha256:[0-9a-f]{64}$')
            self.assertTrue({'linux/amd64', 'linux/arm64'} <= set(lock['images'][name]['platforms']))
            self.assertTrue(lock['images'][name]['releaseApi'].startswith('https://api.github.com/repos/'))
            self.assertEqual(c['resources'], {'requests': {'cpu': resources[0], 'memory': resources[1]},
                                            'limits': {'cpu': resources[2], 'memory': resources[3]}})
            self.assertNotIn('hostNetwork', pod)
            for port in c['ports']:
                self.assertNotIn('hostPort', port)

    def test_health_and_network_exposure_are_internal(self):
        probes = {'prometheus': ('/-/ready', 'http', '/-/healthy', 'http'),
                  'grafana': ('/api/health', 'http', '/healthz', 'http'),
                  'kube-state-metrics': ('/readyz', 'telemetry', '/livez', 'http-metrics')}
        for name, (ready, ready_port, live, live_port) in probes.items():
            c = self.obj('Deployment', name)['spec']['template']['spec']['containers'][0]
            self.assertEqual(c['readinessProbe']['httpGet'], {'path': ready, 'port': ready_port})
            self.assertEqual(c['livenessProbe']['httpGet'], {'path': live, 'port': live_port})
            svc = self.obj('Service', name)['spec']
            self.assertEqual(svc['type'], 'ClusterIP')
            self.assertNotIn('externalIPs', svc)
            self.assertNotIn('loadBalancerIP', svc)
            self.assertEqual(svc['selector'], self.obj('Deployment', name)['spec']['selector']['matchLabels'])
            self.assertFalse(any('nodePort' in port for port in svc['ports']))

    def test_grafana_separates_dependency_readiness_from_bounded_process_probes(self):
        c = self.obj('Deployment', 'grafana')['spec']['template']['spec']['containers'][0]
        self.assertEqual(c['readinessProbe'], {'httpGet': {'path': '/api/health', 'port': 'http'},
                                             'periodSeconds': 5, 'timeoutSeconds': 3})
        self.assertEqual(c['livenessProbe'], {'httpGet': {'path': '/healthz', 'port': 'http'},
                                            'initialDelaySeconds': 30, 'periodSeconds': 10, 'timeoutSeconds': 3})
        self.assertEqual(c['startupProbe'], {'httpGet': {'path': '/healthz', 'port': 'http'},
                                           'periodSeconds': 5, 'timeoutSeconds': 3, 'failureThreshold': 36})
        self.assertEqual(c['startupProbe']['periodSeconds'] * c['startupProbe']['failureThreshold'], 180)

    def test_storage_and_config_updates_survive_pod_replacement(self):
        for name, path in [('prometheus', '/prometheus'), ('grafana', '/var/lib/grafana')]:
            pvc = self.obj('PersistentVolumeClaim', name + '-data')['spec']
            self.assertEqual(pvc, {'accessModes': ['ReadWriteOnce'], 'storageClassName': 'standard',
                                  'resources': {'requests': {'storage': '1Gi'}}})
            pod = self.obj('Deployment', name)['spec']['template']['spec']
            volumes = {v['name']: v for v in pod['volumes']}
            mounts = pod['containers'][0]['volumeMounts']
            data = next(m for m in mounts if m['mountPath'] == path)
            self.assertEqual(volumes[data['name']]['persistentVolumeClaim']['claimName'], name + '-data')
            for mount in mounts:
                self.assertNotIn('subPath', mount)
                if 'configMap' in volumes[mount['name']]:
                    self.assertTrue(mount['readOnly'])
            if name == 'grafana':
                tmp = next(m for m in mounts if m['mountPath'] == '/tmp')
                self.assertEqual(volumes[tmp['name']]['emptyDir'], {})
        self.assertEqual({o['metadata']['name'] for o in self.objects if o['kind'] == 'ConfigMap'},
                         {'prometheus-config', 'prometheus-rules', 'grafana-config', 'grafana-datasources',
                          'grafana-dashboard-provider', 'grafana-dashboards'})
        self.assertEqual(self.config('prometheus-rules', 'helmsman.rules.yaml'), (STACK / 'rules/helmsman.rules.yaml').read_text())
        self.assertEqual(json.loads(self.config('grafana-dashboards', 'helmsman-overview.json'))['uid'], 'helmsman-overview')

    def test_scraping_excludes_other_namespaces_pods_and_ports(self):
        config = yaml_load(self.config('prometheus-config', 'prometheus.yml'))[0]
        self.assertEqual(config['storage']['tsdb']['retention'], {'time': '6h', 'size': '256MB'})
        self.assertEqual(config['rule_files'], ['/etc/prometheus/rules/*.yaml'])
        self.assertEqual({job['job_name'] for job in config['scrape_configs']}, {'helmsman-services', 'kube-state-metrics'})
        job = next(j for j in config['scrape_configs'] if j['job_name'] == 'helmsman-services')
        self.assertEqual(job['kubernetes_sd_configs'], [{'role': 'pod', 'namespaces': {'names': ['helmsman']}}])
        self.assertTrue(job['honor_labels'])
        self.assertEqual((job['scrape_interval'], job['scrape_timeout'], job['metrics_path']), ('5s', '3s', '/metrics'))
        relabels = job['relabel_configs']

        def selected(**updates):
            labels = {'__meta_kubernetes_namespace': 'helmsman', '__meta_kubernetes_pod_label_app_kubernetes_io_name': 'gateway',
                      '__meta_kubernetes_pod_phase': 'Running', '__meta_kubernetes_pod_ready': 'true',
                      '__meta_kubernetes_pod_container_port_name': 'http', '__meta_kubernetes_pod_container_port_number': '8080'}
            labels.update(updates)
            return all(re.fullmatch(rule['regex'], ';'.join(labels.get(k, '') for k in rule['source_labels']))
                       for rule in relabels if rule.get('action') == 'keep')

        self.assertTrue(selected())
        for name in SERVICES:
            self.assertTrue(selected(__meta_kubernetes_pod_label_app_kubernetes_io_name=name))
        for field, value in [('__meta_kubernetes_namespace', 'other'), ('__meta_kubernetes_pod_label_app_kubernetes_io_name', 'prometheus'),
                             ('__meta_kubernetes_pod_phase', 'Pending'), ('__meta_kubernetes_pod_ready', 'false'),
                             ('__meta_kubernetes_pod_container_port_name', 'admin'), ('__meta_kubernetes_pod_container_port_number', '9090')]:
            self.assertFalse(selected(**{field: value}), (field, value))
        self.assertEqual({r['target_label'] for r in relabels if 'target_label' in r}, {'service', 'namespace', 'pod'})
        ksm = next(j for j in config['scrape_configs'] if j['job_name'] == 'kube-state-metrics')
        self.assertEqual(ksm['static_configs'], [{'targets': ['kube-state-metrics:8080']}])
        self.assertNotIn('relabel_configs', ksm)
        containers = {name: self.obj('Deployment', name)['spec']['template']['spec']['containers'][0]
                      for name in ['prometheus', 'kube-state-metrics']}
        self.assertIn('--web.enable-lifecycle', containers['prometheus']['args'])
        self.assertNotIn('--web.enable-admin-api', containers['prometheus']['args'])
        self.assertIn('--namespaces=helmsman', containers['kube-state-metrics']['args'])
        self.assertIn('--resources=pods,deployments,horizontalpodautoscalers', containers['kube-state-metrics']['args'])

    def test_grafana_shared_sqlite_pools_use_explicit_wal(self):
        ini = configparser.ConfigParser()
        ini.read_string(self.config('grafana-config', 'grafana.ini'))
        self.assertTrue(ini.getboolean('database', 'wal'))
        self.assertFalse(ini.has_option('database', 'url'))
        self.assertFalse(ini.has_option('database', 'password'))

    def test_grafana_has_readonly_provisioning_and_external_random_secret(self):
        ini = configparser.ConfigParser()
        ini.read_string(self.config('grafana-config', 'grafana.ini'))
        for section, key, value in [('analytics', 'reporting_enabled', False), ('analytics', 'check_for_updates', False),
                ('analytics', 'check_for_plugin_updates', False), ('plugins', 'preinstall_disabled', True),
                ('plugins', 'preinstall_auto_update', False), ('plugins', 'public_key_retrieval_disabled', True),
                ('plugins', 'public_key_retrieval_on_startup', False), ('plugins', 'plugin_admin_enabled', False),
                ('auth.anonymous', 'enabled', True), ('auth', 'disable_login_form', True)]:
            self.assertEqual(ini.getboolean(section, key), value)
        self.assertEqual(ini['auth.anonymous']['org_role'], 'Viewer')
        self.assertFalse(ini.has_option('security', 'admin_password'))
        c = self.obj('Deployment', 'grafana')['spec']['template']['spec']['containers'][0]
        env = {item['name']: item for item in c['env']}
        self.assertEqual(env['GF_SECURITY_ADMIN_PASSWORD']['valueFrom']['secretKeyRef'], {'name': 'grafana-admin', 'key': 'password'})
        self.assertNotIn('value', env['GF_SECURITY_ADMIN_PASSWORD'])
        source = yaml_load(self.config('grafana-datasources', 'datasources.yaml'))[0]
        self.assertEqual(source['datasources'], [{'name': 'Prometheus', 'uid': 'helmsman-prometheus', 'type': 'prometheus',
                         'access': 'proxy', 'url': 'http://prometheus:9090', 'isDefault': True, 'editable': False}])
        provider = yaml_load(self.config('grafana-dashboard-provider', 'dashboard-provider.yaml'))[0]['providers'][0]
        self.assertEqual(provider['options']['path'], '/var/lib/grafana/dashboards')
        self.assertFalse(provider['disableDeletion'])
        self.assertFalse(provider['editable'])
        self.assertEqual(provider['updateIntervalSeconds'], 10)


if __name__ == '__main__':
    unittest.main()
