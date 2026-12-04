"""Git-owned opt-in HPA profile and narrowly scoped ArgoCD replica ownership."""
import json
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
HELM = str(ROOT / '.tools/platform/bin/helm')


def render(enabled, mode='published'):
    raw = subprocess.check_output([HELM, 'template', 'helmsman-root', 'deploy/argocd/apps',
        '--set', 'autoscalingEnabled=' + str(enabled).lower(), '--set-string', 'imageMode=' + mode], cwd=ROOT, text=True)
    return json.loads(subprocess.check_output(['ruby', '-ryaml', '-rjson', '-e',
        'puts JSON.generate(YAML.load_stream(STDIN.read).compact)'], input=raw, text=True))


class HPAGitOpsTests(unittest.TestCase):
    def test_opt_in_adds_only_two_overlays_and_ignores_only_their_replicas(self):
        apps = render(True)
        self.assertEqual(len(apps), 6)
        for app in apps:
            spec = app['spec'];name = spec['source']['helm']['releaseName']
            files = spec['source']['helm']['valueFiles']
            if name in {'gateway', 'orders'}:
                self.assertEqual(files[-1], '../../deploy/' + name + '/autoscaling.yaml')
                self.assertEqual(spec['ignoreDifferences'], [{'group': 'apps', 'kind': 'Deployment', 'name': name,
                    'namespace': 'helmsman', 'jsonPointers': ['/spec/replicas']}])
                self.assertIn('RespectIgnoreDifferences=true', spec['syncPolicy']['syncOptions'])
            else:
                self.assertNotIn('ignoreDifferences', spec)
                self.assertNotIn('RespectIgnoreDifferences=true', spec['syncPolicy']['syncOptions'])
                self.assertFalse(any('autoscaling.yaml' in value for value in files))

    def test_fixed_profile_keeps_existing_value_files_and_sync_behavior(self):
        for mode in ['published', 'local']:
            for app in render(False, mode):
                spec = app['spec']
                self.assertNotIn('ignoreDifferences', spec)
                self.assertNotIn('RespectIgnoreDifferences=true', spec['syncPolicy']['syncOptions'])
                self.assertFalse(any('autoscaling.yaml' in value for value in spec['source']['helm']['valueFiles']))

    def test_project_allows_namespaced_hpa_but_no_cluster_resource_access(self):
        raw = subprocess.check_output(['ruby', '-ryaml', '-rjson', '-e',
            'puts JSON.generate(YAML.load_stream(File.read(ARGV[0])))', 'deploy/argocd/projects.yaml'], cwd=ROOT, text=True)
        project = next(value for value in json.loads(raw) if value['metadata']['name'] == 'helmsman-services')
        self.assertIn({'group': 'autoscaling', 'kind': 'HorizontalPodAutoscaler'}, project['spec']['namespaceResourceWhitelist'])
        self.assertEqual(project['spec']['clusterResourceWhitelist'], [])


if __name__ == '__main__':
    unittest.main()
