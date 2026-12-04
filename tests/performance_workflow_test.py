"""Trust, evidence, and cleanup contracts for the native local evidence gate."""
import fnmatch
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from publication_workflow_test import expression_matches, load_workflow

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github/workflow-examples/local-evidence.yml'


class PerformanceWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch('publication_workflow_test.WORKFLOW', WORKFLOW):
            cls.workflow = load_workflow()
        cls.quality = cls.workflow['jobs']['quality']
        cls.live = cls.workflow['jobs']['performance']

    def test_only_main_or_exact_review_branch_push_or_manual_events_run_the_gate(self):
        self.assertEqual(set(self.workflow['on']), {'push', 'workflow_dispatch'})
        self.assertEqual(set(self.workflow['jobs']), {'quality', 'performance'})
        self.assertEqual(self.workflow['on']['push']['branches'], ['main', 'codex/monitoring-gate'])
        for job in (self.quality, self.live):
            for repository in ('amovingman/Helmsman', 'fork/Helmsman'):
                for ref in ('refs/heads/main', 'refs/heads/codex/monitoring-gate', 'refs/heads/topic',
                            'refs/heads/codex/monitoring-gate-extra', 'refs/pull/12/merge'):
                    for event in ('push', 'workflow_dispatch', 'pull_request', 'pull_request_target'):
                        expected = (repository == 'amovingman/Helmsman' and
                                    ref in {'refs/heads/main', 'refs/heads/codex/monitoring-gate'} and
                                    event in {'push', 'workflow_dispatch'})
                        with self.subTest(repository=repository, ref=ref, event=event):
                            self.assertIs(expression_matches(job['if'], repository, ref, event), expected)
            self.assertNotIn('continue-on-error', job)
        self.assertEqual(self.live['needs'], 'quality')
        self.assertFalse(self.workflow['concurrency']['cancel-in-progress'])

    def test_native_runner_read_only_scopes_and_step_local_registry_token(self):
        self.assertEqual(self.workflow['permissions'], {'contents': 'read'})
        self.assertEqual(self.quality['permissions'], {'contents': 'read'})
        self.assertEqual(self.live['permissions'], {'contents': 'read', 'packages': 'read'})
        for job in (self.quality, self.live):
            self.assertEqual(job['runs-on'], 'ubuntu-24.04')
            checkout = next(s for s in job['steps'] if s.get('uses', '').startswith('actions/checkout@'))
            self.assertFalse(checkout['with']['persist-credentials'])
            self.assertEqual(checkout['with']['fetch-depth'], 0)
        self.assertEqual(self.live['env']['DOCKER_HOST'], 'unix:///var/run/docker.sock')
        self.assertEqual(self.live['env']['DOCKER_CONFIG'], '${{ github.workspace }}/.tools/docker-config')
        self.assertEqual(self.live['env']['KUBECONFIG'], '${{ github.workspace }}/.cache/helmsman-kubeconfig')
        self.assertEqual(set(self.live['env']), {'DOCKER_HOST', 'DOCKER_CONFIG', 'KUBECONFIG'})
        self.assertEqual(self.live['timeout-minutes'], 90)
        tokens = [s for s in self.live['steps'] if 'GHCR_TOKEN' in s.get('env', {})]
        self.assertEqual(len(tokens), 1)
        phase = "${{ github.ref == 'refs/heads/codex/monitoring-gate' && 'capacity' || 'all' }}"
        self.assertEqual(tokens[0]['env'], {'GHCR_TOKEN': '${{ secrets.GITHUB_TOKEN }}',
                         'GHCR_USERNAME': '${{ github.actor }}', 'PERFORMANCE_PHASE': phase})
        self.assertEqual(tokens[0]['run'], 'python3 scripts/run-performance.py --phase "$PERFORMANCE_PHASE" --output .cache/local-evidence')
        for ref, expected in [('refs/heads/main', 'all'), ('refs/heads/codex/monitoring-gate', 'capacity'),
                              ('refs/heads/codex/monitoring-gate-extra', 'all')]:
            for event in ('push', 'workflow_dispatch'):
                with self.subTest(ref=ref, event=event):
                    self.assertEqual(expression_matches(tokens[0]['env']['PERFORMANCE_PHASE'][3:-2],
                                                        'amovingman/Helmsman', ref, event), expected)
        self.assertNotIn('if', tokens[0])
        self.assertNotIn('continue-on-error', tokens[0])
        self.assertNotIn('env', self.workflow)
        self.assertNotRegex(json.dumps(self.workflow), r'secrets\.(?:PAT|DEPLOY_KEY|SSH_KEY)')

    def test_quality_installs_tools_before_the_repository_checks(self):
        steps = self.quality['steps']
        install = next(i for i, s in enumerate(steps) if s.get('run') == 'python3 scripts/install-platform-tools.py')
        checks = next(i for i, s in enumerate(steps) if s.get('run') == 'make check')
        self.assertLess(install, checks)
        self.assertEqual(steps[checks]['env'], {'PROMTOOL_DOCKER_CONTEXT': 'default'})
        for job in (self.quality, self.live):
            go = next(s for s in job['steps'] if s.get('uses', '').startswith('actions/setup-go@'))
            self.assertEqual(go['with'], {'go-version-file': 'go.mod', 'cache': False})
            go_index = job['steps'].index(go)
            helper_index = next(i for i, s in enumerate(job['steps']) if 'scripts/install-platform-tools.py' in s.get('run', ''))
            self.assertLess(go_index, helper_index)
            for step in job['steps']:
                if 'uses' in step:
                    self.assertRegex(step['uses'], r'^actions/[a-z-]+@[0-9a-f]{40}$')
        self.assertIn('scripts/install-platform-tools.py', '\n'.join(s.get('run', '') for s in self.live['steps']))

    def test_cleanup_precedes_evidence_export_and_preserves_its_status(self):
        steps = self.live['steps']
        fixture = next(i for i, s in enumerate(steps) if s.get('id') == 'fixture-cleanup')
        cluster = next(i for i, s in enumerate(steps) if s.get('id') == 'cluster-cleanup')
        upload = next(i for i, s in enumerate(steps) if s.get('uses', '').startswith('actions/upload-artifact@'))
        self.assertLess(fixture, cluster)
        self.assertLess(cluster, upload)
        self.assertEqual(steps[fixture]['if'], 'always()')
        self.assertEqual(steps[cluster]['if'], "always() && steps.fixture-cleanup.outcome == 'success'")
        self.assertIn('python3 scripts/gitops-fixture.py stop', steps[fixture]['run'])
        self.assertIn('test -f .cache/helmsman-local/owner.json', steps[cluster]['run'])
        self.assertIn('bash scripts/local-cluster.sh down', steps[cluster]['run'])
        for step, name in ((steps[fixture], 'fixture'), (steps[cluster], 'cluster')):
            self.assertIn('cleanup-' + name + '.json', step['run'])
            self.assertIn('exit "$cleanup_status"', step['run'])
        self.assertEqual(steps[upload]['if'], 'always()')
        self.assertEqual(steps[upload]['with']['path'], '.cache/local-evidence')
        self.assertEqual(steps[upload]['with']['name'], 'local-evidence-linux-amd64')
        self.assertTrue(steps[upload]['with']['include-hidden-files'])
        self.assertEqual(steps[upload]['with']['retention-days'], 14)
        self.assertEqual(steps[upload]['with']['if-no-files-found'], 'warn')

    def test_performance_dependencies_trigger_gate_but_docs_and_image_updates_do_not(self):
        patterns = self.workflow['on']['push']['paths']
        expected_patterns = {'.github/workflows/local-evidence.yml', 'scripts/run-performance.py',
                             'scripts/performance-summary.py', 'scripts/monitoring-runtime.py',
                             'scripts/check-monitoring.py', 'scripts/check-ingress-recovery.py', 'tests/k6/capacity.js',
                             'tests/k6/gitops-rollout.js', 'tests/k6/common.js',
                             'tests/performance_*_test.py', 'deploy/platform/monitoring/**', 'Makefile'}
        self.assertEqual(set(patterns), expected_patterns)
        for path in ('.github/workflows/local-evidence.yml', 'scripts/run-performance.py',
                     'scripts/performance-summary.py', 'scripts/monitoring-runtime.py', 'scripts/check-monitoring.py', 'scripts/check-ingress-recovery.py',
                     'tests/k6/capacity.js', 'tests/k6/gitops-rollout.js', 'tests/k6/common.js',
                     'tests/performance_summary_test.py', 'tests/performance_load_test.py',
                     'tests/performance_workflow_test.py', 'deploy/platform/monitoring/workloads.yaml',
                     'deploy/platform/monitoring/rules/helmsman.rules.yaml',
                     'deploy/platform/monitoring/dashboards/helmsman-overview.json', 'Makefile'):
            self.assertTrue(any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns), path)
        for path in ('docs/evidence/run/result.json', 'README.md', 'deploy/gateway/image-amd64.json',
                     'deploy/gateway/release-amd64.json', 'tests/hpa_chart_test.py'):
            self.assertFalse(any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns), path)

    def test_all_run_steps_parse_as_shell_and_no_force_push_or_manual_sync_exists(self):
        commands = []
        for job in (self.quality, self.live):
            for step in job['steps']:
                if 'run' in step:
                    commands.append(step['run'])
                    result = subprocess.run(['bash', '-n'], input=step['run'], capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotRegex('\n'.join(commands), r'git\s+push|kubectl\s+set\s+image|argocd\s+app\s+sync|helm\s+rollback')

    def test_cleanup_failures_keep_failure_exit_status_and_safe_evidence(self):
        fixture = next(s for s in self.live['steps'] if s.get('id') == 'fixture-cleanup')
        cluster = next(s for s in self.live['steps'] if s.get('id') == 'cluster-cleanup')
        for step, name, exit_code, owned in ((fixture, 'fixture', 7, False),
                                              (fixture, 'fixture', 0, False),
                                              (cluster, 'cluster', 9, True),
                                              (cluster, 'cluster', 0, True),
                                              (cluster, 'cluster', 0, False)):
            with self.subTest(name=name, exit_code=exit_code, owned=owned), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                shim = root / 'shim'
                shim.mkdir()
                for executable in ('python3', 'bash'):
                    path = shim / executable
                    path.write_text('#!/bin/sh\nprintf "owned cleanup stub\\n"\nexit "$CLEANUP_EXIT"\n')
                    path.chmod(0o700)
                if owned:
                    owner = root / '.cache/helmsman-local/owner.json'
                    owner.parent.mkdir(parents=True)
                    owner.write_text('{}')
                environment = dict(os.environ, PATH=str(shim) + os.pathsep + os.environ['PATH'], CLEANUP_EXIT=str(exit_code))
                process = subprocess.run(['/bin/bash', '-e', '-c', step['run']], cwd=root,
                                         env=environment, capture_output=True, text=True)
                self.assertEqual(process.returncode, exit_code, process.stderr)
                report = json.loads((root / ('.cache/local-evidence/cleanup-' + name + '.json')).read_text())
                self.assertEqual(report['exitCode'], exit_code)
                if name == 'cluster':
                    self.assertEqual(report['needed'], owned)
                log = root / ('.cache/local-evidence/cleanup-' + name + '.txt')
                self.assertEqual(log.exists(), name == 'fixture' or owned)
                if log.exists():
                    self.assertIn('owned cleanup stub', log.read_text())


if __name__ == '__main__':
    unittest.main()
