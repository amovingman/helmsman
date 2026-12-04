"""Exercise the reference-delivery workflow's trust and loop-prevention gates."""
import fnmatch
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from publication_workflow_test import expression_matches, load_workflow


ROOT = Path(__file__).resolve().parents[1]


def needs(job):
    value = job.get('needs', [])
    return {value} if isinstance(value, str) else set(value)


def downloads(job):
    return {step['with']['path']: step['with'] for step in job['steps']
            if step.get('uses', '').startswith('actions/download-artifact@')}


def command_step(job, fragment):
    return next(step for step in job['steps'] if fragment in step.get('run', ''))


class ReferenceWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = load_workflow()
        cls.jobs = cls.workflow['jobs']
        cls.update = cls.jobs['update-deploy']
        cls.verify = cls.jobs['verify-deploy']

    def test_fresh_quality_jobs_install_the_required_chart_tool_before_tests(self):
        checks = json.loads(subprocess.check_output([
            'ruby', '-ryaml', '-rjson', '-e',
            'puts JSON.generate(YAML.load_file(ARGV[0], aliases: true))',
            str(ROOT / '.github/workflow-examples/checks.yml')], text=True))
        for job, test_command in ((self.jobs['build-test'], 'make check'),
                                  (checks['jobs']['go'], 'make container-helper-tests')):
            steps = job['steps']
            checkout = next(step for step in steps if step.get('uses', '').startswith('actions/checkout@'))
            self.assertEqual(checkout['with']['fetch-depth'], 0)
            install = next(i for i, step in enumerate(steps)
                           if step.get('run') == 'python3 scripts/install-platform-tools.py')
            tests = next(i for i, step in enumerate(steps) if test_command in step.get('run', ''))
            self.assertLess(install, tests)
        checkout = next(step for step in self.verify['steps'] if step.get('uses', '').startswith('actions/checkout@'))
        self.assertEqual(checkout['with']['fetch-depth'], 0)

    def test_only_trusted_main_events_can_change_git(self):
        condition = self.update['if']
        for repository in ('amovingman/Helmsman', 'fork/Helmsman'):
            for ref in ('refs/heads/main', 'refs/heads/topic', 'refs/pull/12/merge'):
                for event in ('push', 'pull_request', 'pull_request_target', 'workflow_dispatch'):
                    expected = (repository == 'amovingman/Helmsman' and
                                ref == 'refs/heads/main' and
                                event in {'push', 'workflow_dispatch'})
                    with self.subTest(repository=repository, ref=ref, event=event):
                        self.assertIs(expression_matches(condition, repository, ref, event), expected)
        self.assertNotIn('always', condition)
        self.assertNotIn('continue-on-error', self.update)

    def test_only_updater_has_repository_write_scope(self):
        self.assertEqual(self.workflow['permissions'], {'contents': 'read'})
        self.assertEqual([name for name, job in self.jobs.items()
                          if job['permissions'].get('contents') == 'write'], ['update-deploy'])
        self.assertEqual([name for name, job in self.jobs.items()
                          if job['permissions'].get('packages') == 'write'], ['publish'])
        self.assertEqual(self.update['permissions'], {'contents': 'write', 'packages': 'read'})
        self.assertEqual(self.verify['permissions'], {'contents': 'read', 'packages': 'read'})
        step = command_step(self.update, 'scripts/update-image-references.py')
        self.assertEqual(step['env'], {'GH_WRITE_TOKEN': '${{ secrets.GITHUB_TOKEN }}',
                                      'GH_WRITE_USERNAME': '${{ github.actor }}'})
        self.assertNotIn('TOKEN', step['run'])
        self.assertNotIn('if', step)
        # Every other job retains its own narrow token scope; no credential can
        # be inherited from a workflow-level token environment.
        self.assertNotIn('env', self.workflow)

    def test_failed_fresh_pull_blocks_git_update_and_verification(self):
        self.assertEqual(needs(self.update), {'publish', 'pull-test'})
        self.assertEqual(needs(self.verify), {'publish', 'pull-test', 'update-deploy'})
        for job in (self.update, self.verify):
            self.assertNotIn('continue-on-error', job)
            self.assertNotIn('always', job.get('if', ''))
        proof = self.jobs['pull-test']
        self.assertEqual(proof['outputs']['verification-artifact-id'],
                         '${{ steps.verification.outputs.artifact-id }}')
        upload = next(step for step in proof['steps'] if step.get('id') == 'verification')
        self.assertEqual(upload['with']['path'], '.cache/publication-pull')
        self.assertEqual(upload['if'], 'always()')
        # Uploading failure evidence must not make the producing job succeed.
        self.assertNotIn('continue-on-error', command_step(proof, 'publish-images.py pull-test'))

    def test_consumers_download_exact_same_run_authenticated_artifacts(self):
        expected = {
            '.cache/publication-publish': '${{ needs.publish.outputs.release-artifact-id }}',
            '.cache/publication-pull': '${{ needs.pull-test.outputs.verification-artifact-id }}',
        }
        for job in (self.update, self.verify):
            actual = downloads(job)
            for path, artifact in expected.items():
                self.assertEqual(actual[path]['artifact-ids'], artifact)
            for options in actual.values():
                self.assertEqual(options['digest-mismatch'], 'error')
                self.assertIs(options['merge-multiple'], True)
                self.assertFalse({'name', 'pattern', 'run-id', 'github-token'} & set(options))
        self.assertEqual(downloads(self.verify)['.cache/reference-update']['artifact-ids'],
                         '${{ needs.update-deploy.outputs.update-artifact-id }}')
        self.assertEqual(self.update['outputs']['update-artifact-id'],
                         '${{ steps.update.outputs.artifact-id }}')

    def test_updater_receives_all_proofs_and_uses_canonical_remote(self):
        command = command_step(self.update, 'scripts/update-image-references.py')['run']
        for argument in ('--release .cache/publication-publish/release.json',
                         '--verification .cache/publication-pull/verification/result.json',
                         '--output .cache/reference-update',
                         '--remote https://github.com/amovingman/Helmsman.git',
                         '--mode github --branch main'):
            self.assertIn(argument, command)
        self.assertNotIn('--services', command)
        self.assertEqual(self.update['outputs']['deployment-sha'],
                         '${{ steps.revision.outputs.deployment-sha }}')

    def test_revision_export_validates_and_exports_only_full_sha(self):
        step = next(step for step in self.update['steps'] if step.get('id') == 'revision')
        good = 'a' * 40
        for revision, succeeds in ((good, True), ('main\nother-output=unsafe', False),
                                   ('deadbee', False), ('', False)):
            with self.subTest(revision=revision), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                result = root / '.cache/reference-update/result.json'
                result.parent.mkdir(parents=True)
                result.write_text(json.dumps({'finalGitSha': revision}))
                output = root / 'outputs'
                process = subprocess.run(['bash', '-e', '-c', step['run']], cwd=root,
                                         env={'PATH': os.environ['PATH'],
                                              'GITHUB_OUTPUT': str(output)},
                                         capture_output=True, text=True)
                self.assertEqual(process.returncode == 0, succeeds, process.stderr)
                if succeeds:
                    self.assertEqual(output.read_text(), f'deployment-sha={good}\n')
                else:
                    self.assertFalse(output.exists())

    def test_fresh_deployment_job_uses_exact_git_commit_and_all_proofs(self):
        self.assertEqual(self.verify['runs-on'], 'ubuntu-24.04')
        checkout = next(step for step in self.verify['steps']
                        if step.get('uses', '').startswith('actions/checkout@'))
        self.assertEqual(checkout['with']['ref'], '${{ needs.update-deploy.outputs.deployment-sha }}')
        self.assertIs(checkout['with']['persist-credentials'], False)
        step = command_step(self.verify, 'scripts/check-reference-deployment.py')
        self.assertEqual(step['env'], {'GHCR_TOKEN': '${{ secrets.GITHUB_TOKEN }}',
                                      'GHCR_USERNAME': '${{ github.actor }}'})
        for argument in ('--release .cache/publication-publish/release.json',
                         '--verification .cache/publication-pull/verification/result.json',
                         '--update-result .cache/reference-update/result.json',
                         '--output .cache/reference-deployment'):
            self.assertIn(argument, step['run'])
        self.assertNotIn('if', step)
        self.assertNotIn('continue-on-error', step)
        commands = '\n'.join(item.get('run', '') for item in self.verify['steps'])
        self.assertIn('scripts/install-platform-tools.py', commands)
        self.assertTrue(any(item.get('uses', '').startswith('actions/setup-go@')
                            for item in self.verify['steps']))

    def test_failure_cleanup_stops_git_before_owned_cluster(self):
        steps = self.verify['steps']
        fixture = next(i for i, step in enumerate(steps)
                       if step.get('run') == 'python3 scripts/gitops-fixture.py stop')
        cluster = next(i for i, step in enumerate(steps)
                       if 'local-cluster.sh down' in step.get('run', ''))
        self.assertLess(fixture, cluster)
        self.assertEqual(steps[fixture]['if'], 'always()')
        self.assertEqual(steps[cluster]['if'], 'always()')
        self.assertIn('test -f .cache/helmsman-local/owner.json', steps[cluster]['run'])

    def test_update_artifact_cannot_include_managed_clones_or_credentials(self):
        for job, path in ((self.update, '.cache/reference-update'),
                          (self.verify, '.cache/reference-deployment')):
            uploads = [step for step in job['steps']
                       if step.get('uses', '').startswith('actions/upload-artifact@')]
            self.assertEqual(len(uploads), 1)
            self.assertEqual(uploads[0]['with']['path'], path)
            self.assertEqual(uploads[0]['if'], 'always()')
            self.assertNotIn('.cache/helmsman-references', uploads[0]['with']['path'])

    def test_source_changes_trigger_but_reference_and_docs_only_changes_do_not(self):
        patterns = self.workflow['on']['push']['paths']
        for path in ('scripts/update-image-references.py', 'scripts/check-reference-deployment.py',
                     'scripts/test-reference-updates.py', 'tests/reference_workflow_test.py',
                     'tests/reference_update_test.py', 'services/orders/main.go',
                     'internal/service/server.go'):
            with self.subTest(path=path):
                self.assertTrue(any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns))
        for path in ('deploy/gateway/image-amd64.json', 'deploy/gateway/release-amd64.json',
                     'deploy/argocd/values.yaml', 'docs/evidence/run/result.json', 'README.md'):
            with self.subTest(path=path):
                self.assertFalse(any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns))
        # The workflow token's push suppression is the first loop guard; path
        # filtering also suppresses a human replay of a references-only commit.
        raw = (ROOT / '.github/workflow-examples/images.yml').read_text()
        self.assertIn('GITHUB_TOKEN pushes do not create new push workflow runs', raw)
        self.assertNotRegex(raw, r'(?i)\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]')
        commands = '\n'.join(step.get('run', '') for job in self.jobs.values()
                             for step in job['steps'])
        self.assertNotRegex(commands, r'git\s+push[^\n]*(?:--force|\s-f\b)')
        self.assertNotRegex(json.dumps(self.workflow), r'secrets\.(?:PAT|DEPLOY_KEY|SSH_KEY)')
        self.assertNotIn('pull_request_target', self.workflow['on'])


if __name__ == '__main__':
    unittest.main()
