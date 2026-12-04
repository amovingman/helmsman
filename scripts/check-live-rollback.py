#!/usr/bin/env python3
"""Observe baseline → published release → real Git revert on fresh native AMD64.

The owned smart-HTTP Git fixture preserves real published commit SHAs. Only its
loopback remote is pushed; GitHub main and retained clusters are never rolled
back. Publication/workflow proofs are bound to saved, verified P3.2/P3.3 inputs.
"""
import argparse
import base64
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('live_release_observer', ROOT / 'scripts/verify-release.py')
VERIFY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFY)
BOOT, OBSERVE, UPDATE = VERIFY.BOOT, VERIFY.OBSERVE, VERIFY.DEPLOY.UPDATE
require = OBSERVE.require
RELEASED = '0976b68f0979d8e644ef38d969d686197755eebe'
BASELINE = '56ee4ae2c1263de3224225c053038b8138a4cc9d'
SECRET_NAME = 'helmsman-ghcr-pull'


def validate_context(environment, architecture):
    require(environment.get('GITHUB_ACTIONS') == 'true' and
            environment.get('GITHUB_REPOSITORY') == 'amovingman/Helmsman' and
            environment.get('GITHUB_REF') in {'refs/heads/main', 'refs/heads/codex/live-gitops-rollback'} and
            environment.get('GITHUB_EVENT_NAME') in {'push', 'workflow_dispatch'},
            'Live rollback requires the trusted main or dedicated review-branch CI workflow')
    require(architecture in {'x86_64', 'amd64'}, 'Native AMD64 required; emulation is not this gate')
    require(environment.get('GHCR_TOKEN') and not any(c.isspace() for c in environment['GHCR_TOKEN']) and
            re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,99}', environment.get('GHCR_USERNAME', '')),
            'A temporary read-only registry workflow token is required')


def release_pair(root):
    paths = {'baseline': ('docs/evidence/2026-11-25-image-publishing/ghcr', BASELINE),
             'released': ('docs/evidence/2026-11-25-reference-automation/remote-03', RELEASED)}
    pair = {}
    for label, (directory, revision) in paths.items():
        directory = root / directory
        release, digest = UPDATE.validate_proof(directory / 'publish/release.json', directory / 'pull/verification/result.json')
        require(release['platform'] == 'linux/amd64' and release['repositoryPrefix'] == 'ghcr.io/amovingman/helmsman',
                'Expected verified native AMD64 GHCR publications')
        images = VERIFY.expected_images(root, revision, 'amd64')
        records = {image['service']: image for image in release['images']}
        for name, image in images.items():
            require(all(image[key] == records[name][key] for key in ('reference', 'configDigest', 'digest')) and
                    image['sourceGitSha'] == release['source']['gitSha'] and
                    image['verificationManifestSha256'] == digest,
                    'Committed receipt differs from real publication/pull proof: ' + name)
        pair[label] = {'gitSha': revision, 'sourceGitSha': release['source']['gitSha'],
                       'manifestSha256': digest, 'images': images}
    validate_restoration(pair['baseline']['images'], pair['released']['images'], pair['baseline']['images'])
    return pair


def validate_restoration(baseline, released, restored):
    require(set(baseline) == set(released) == set(restored) == set(OBSERVE.SERVICES), 'Expected six distinct services')
    for name in OBSERVE.SERVICES:
        require(baseline[name]['reference'] != released[name]['reference'], 'Release must change the actual image: ' + name)
        require(all(restored[name][key] == baseline[name][key] for key in ('reference', 'configDigest', 'sourceGitSha')),
                'Revert did not restore baseline runtime/source identity: ' + name)


def push_fixture(runner):
    runner.ownership()
    runner.check_origin()
    require(runner.git('branch', '--show-current').strip() == 'main' and
            not runner.git('status', '--porcelain').strip(), 'Expected clean fixture main before push')
    runner.git('-c', 'core.hooksPath=/dev/null', 'push', 'origin', 'HEAD:refs/heads/main')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = UPDATE.fresh_output(args.output)
    result = {'schemaVersion': 1, 'status': 'failed', 'startedAt': BOOT.now(), 'stages': [],
              'scope': 'Real Git fixture baseline/release/revert, native AMD64 private digest pulls and three business checks; no timing or availability SLO'}
    commands, environment = [], dict(os.environ)
    environment['PATH'] = str(ROOT / '.tools/platform/bin') + os.pathsep + environment.get('PATH', '')
    environment['KUBECONFIG'] = str(BOOT.LOCAL.KUBECONFIG)
    os.environ.update(PATH=environment['PATH'], KUBECONFIG=environment['KUBECONFIG'])

    def run(command, label, timeout=180):
        entry = {'command': command, 'startedAt': BOOT.now()}
        commands.append(entry)
        try:
            completed = subprocess.run(command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=timeout)
            entry.update(exitCode=completed.returncode, completedAt=BOOT.now())
            text = completed.stdout + completed.stderr
        except subprocess.TimeoutExpired as error:
            entry.update(exitCode=None, timedOut=True, completedAt=BOOT.now())
            def captured(value):
                return value.decode(errors='replace') if isinstance(value, bytes) else (value or '')
            text = captured(error.stdout) + captured(error.stderr)
        for key in ('GHCR_TOKEN', 'DEMO_PASSWORD', 'AUTH_SIGNING_KEY'):
            if environment.get(key):
                text = text.replace(environment[key], '[REDACTED]')
        (output / (label + '.txt')).write_text(OBSERVE.safe_text(text))
        require(not entry.get('timedOut'), label + ' timed out; see retained safe partial output')
        require(completed.returncode == 0, label + ' failed; see safe command output')
        return completed.stdout.strip()

    try:
        validate_context(environment, platform.machine())
        require(not (BOOT.LOCAL.STATE / 'owner.json').exists() and not (BOOT.STATE / 'fixture.json').exists(),
                'Use a fresh runner; preserve existing cluster and fixture ownership')
        require(run(['docker', 'info', '--format', '{{.Architecture}}'], 'engine-architecture') in {'x86_64', 'amd64'},
                'Docker engine must also be native AMD64')
        checkout = run(['git', 'rev-parse', 'HEAD'], 'checkout-sha')
        require(not run(['git', 'status', '--porcelain'], 'checkout-status'), 'CI checkout must be clean')
        require(run(['git', 'rev-parse', '--is-shallow-repository'], 'git-history') == 'false', 'Full Git history is required')
        require(run(['git', 'rev-parse', RELEASED + '^'], 'baseline-parent') == BASELINE, 'Recorded release parent changed')
        pair = release_pair(ROOT)
        OBSERVE.write_json(output / 'publication-identities.json', pair)
        result.update(checkoutGitSha=checkout, publications={label: {k: value[k] for k in ('gitSha', 'sourceGitSha', 'manifestSha256')}
                                                          for label, value in pair.items()})
        for name, command in [('git', ['git', '--version']), ('kind', ['kind', 'version']),
                              ('kubectl', ['kubectl', 'version', '--client', '-o', 'json']), ('helm', ['helm', 'version', '--short'])]:
            run(command, 'version-' + name)
        result['host'] = {'os': platform.system(), 'architecture': platform.machine(), 'logicalCPUs': os.cpu_count(),
                          'python': platform.python_version()}
        run(['bash', 'scripts/local-cluster.sh', 'up'], 'local-bootstrap', 1500)
        owner = BOOT.LOCAL.owned_cluster()
        BOOT.require_application_namespace(owner)
        require(not BOOT.LOCAL.kube('get', 'secret', SECRET_NAME, '-n', 'helmsman', '--ignore-not-found', '-o', 'name').strip(),
                'Refuse to replace an existing registry Secret')
        auth = base64.b64encode((environment['GHCR_USERNAME'] + ':' + environment['GHCR_TOKEN']).encode()).decode()
        secret = {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': SECRET_NAME, 'namespace': 'helmsman',
                  'labels': {'helmsman.dev/local-owner': owner['runId']}}, 'type': 'kubernetes.io/dockerconfigjson',
                  'stringData': {'.dockerconfigjson': json.dumps({'auths': {'ghcr.io': {'auth': auth}}})}}
        BOOT.LOCAL.kube('create', '-f', '-', data=json.dumps(secret), private=True)
        run(['bash', 'scripts/bootstrap-argocd.sh', 'install', '--output', str(output / 'bootstrap-install')], 'argocd-install', 900)
        source = BOOT.STATE / ('source-rollback-' + uuid.uuid4().hex)
        run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--no-local', '--', str(ROOT), str(source)], 'fixture-clone')
        run(['git', '-C', str(source), 'checkout', '-B', 'main', BASELINE], 'fixture-baseline')
        run(['python3', 'scripts/gitops-fixture.py', 'start', '--source', str(source)], 'fixture-start', 900)
        run(['bash', 'scripts/bootstrap-argocd.sh', 'activate', '--repo-url', OBSERVE.CLUSTER_REPO,
             '--image-mode', 'published', '--image-pull-secret', SECRET_NAME,
             '--output', str(output / 'bootstrap-activate')], 'published-activate')
        runner = OBSERVE.Runner(output)
        runner.fixture = json.loads((BOOT.STATE / 'fixture.json').read_text())
        runner.repo = source
        runner.ownership()
        runner.check_origin()
        credentials = json.loads((BOOT.LOCAL.STATE / 'credentials.json').read_text())
        environment.update({key: credentials[key] for key in ('DEMO_PASSWORD', 'AUTH_SIGNING_KEY')})
        nodes = runner.get('nodes', namespace='default')['items']
        result['nodes'] = [{'name': node['metadata']['name'], 'capacity': node['status']['capacity'],
                            'nodeInfo': {k: node['status']['nodeInfo'].get(k) for k in ('architecture', 'kubeletVersion', 'containerRuntimeVersion')}}
                           for node in nodes]

        def stage(label, revision, images):
            directory = output / label
            directory.mkdir()
            record = {'name': label, 'gitSha': revision, 'startedAt': BOOT.now(), 'status': 'failed'}
            result['stages'].append(record)
            print(label + ': waiting for automatic reconciliation', flush=True)
            started = time.monotonic()
            runner.ownership()
            while True:
                state = VERIFY.observe(runner, directory, OBSERVE.CLUSTER_REPO)
                try:
                    identities = VERIFY.validate_snapshot(*state, images, revision, OBSERVE.CLUSTER_REPO)
                    break
                except OBSERVE.GitOpsError as error:
                    require(time.monotonic() - started < 480, label + ' timed out: ' + str(error))
                    time.sleep(2)
            node_images = []
            for name in OBSERVE.SERVICES:
                image = images[name]
                inspected = json.loads(BOOT.LOCAL.run(['docker', 'exec', 'helmsman-control-plane', 'crictl', 'inspecti', '-o', 'json', image['reference']]))['status']
                require(inspected['id'] == image['configDigest'] and image['reference'] in inspected.get('repoDigests', []),
                        'Node image configuration/manifest identity differs from publication: ' + name)
                node_images.append({'service': name, 'configDigest': inspected['id'], 'repoDigests': inspected['repoDigests']})
            OBSERVE.write_json(directory / 'node-images.json', node_images)
            run(['python3', 'scripts/verify-cluster.py', '--output', str(directory / 'functional')], label + '-business', 300)
            require(json.loads((directory / 'functional/result.json').read_text())['status'] == 'passed', label + ' business verification failed')
            # Bind business recovery to the same still-ready Git revision.
            VERIFY.validate_snapshot(*VERIFY.observe(runner, directory, OBSERVE.CLUSTER_REPO), images, revision, OBSERVE.CLUSTER_REPO)
            record.update(status='passed', completedAt=BOOT.now(), images=identities)
            OBSERVE.write_json(directory / 'result.json', record)
            print(label + ': passed exact SHA, six images and business flow', flush=True)

        stage('01-baseline', BASELINE, pair['baseline']['images'])
        runner.ownership()
        runner.check_origin()
        runner.git('-c', 'core.hooksPath=/dev/null', 'merge', '--ff-only', RELEASED)
        push_fixture(runner)
        stage('02-released', RELEASED, pair['released']['images'])
        runner.ownership()
        runner.check_origin()
        changed = sorted('deploy/' + name + '/' + kind + '-amd64.json' for name in OBSERVE.SERVICES for kind in ('image', 'release'))
        require(sorted(runner.git('diff', '--name-only', BASELINE, RELEASED).splitlines()) == changed, 'Release changed unexpected paths')
        runner.git('-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false', '-c', 'user.name=Helmsman Rollback Test',
                   '-c', 'user.email=rollback@example.invalid', 'revert', '--no-edit', RELEASED)
        rollback = runner.git('rev-parse', 'HEAD').strip()
        require(runner.git('rev-parse', 'HEAD^').strip() == RELEASED and
                not runner.git('diff', BASELINE, rollback).strip(), 'Git revert must restore the complete baseline tree')
        restored = VERIFY.expected_images(source, rollback, 'amd64')
        validate_restoration(pair['baseline']['images'], pair['released']['images'], restored)
        OBSERVE.write_json(output / 'git-revert.json', {'deploymentGitSha': RELEASED, 'rollbackGitSha': rollback,
            'baselineGitSha': BASELINE, 'restoredPaths': changed, 'baselineTree': runner.git('rev-parse', BASELINE + '^{tree}').strip(),
            'rollbackTree': runner.git('rev-parse', rollback + '^{tree}').strip(), 'remoteScope': 'owned loopback fixture only'})
        result['rollbackGitSha'] = rollback
        push_fixture(runner)
        stage('03-rollback', rollback, restored)
        require(run(['git', 'rev-parse', 'HEAD'], 'final-checkout-sha') == checkout and
                not run(['git', 'status', '--porcelain'], 'final-checkout-status'), 'Verification checkout changed')
        result.update(status='passed', applications=7, deployments=6, businessChecks=3)
    except Exception as error:
        result['error'] = OBSERVE.safe_text(error)
    finally:
        result['completedAt'] = BOOT.now()
        OBSERVE.write_json(output / 'commands.json', commands)
        OBSERVE.write_json(output / 'result.json', result)
    require(result['status'] == 'passed', result.get('error', 'Live rollback gate failed'))
    print('PASS: real Git baseline/release/revert, private AMD64 image identities and three business checks')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        print('FAIL: ' + OBSERVE.safe_text(error), file=sys.stderr)
        sys.exit(1)
