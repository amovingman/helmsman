#!/usr/bin/env python3
"""Observe a published Git revision and six running image identities without mutations.

This snapshot gate does not establish a rollback, business-flow success, or timing
SLO by itself. Run it before and after a Git revert and retain both observations.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('release_deployment', ROOT / 'scripts/check-reference-deployment.py')
DEPLOY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DEPLOY)
BOOT, OBSERVE = DEPLOY.BOOT, DEPLOY.OBSERVE
require = OBSERVE.require


def expected_images(repo, revision, architecture):
    require(re.fullmatch(r'[0-9a-f]{40}', revision), 'Expected a full Git commit SHA')
    require(architecture in {'amd64', 'arm64'}, 'Unsupported image architecture')

    def read(path):
        result = subprocess.run(['git', '-C', str(repo), 'show', revision + ':' + path],
                                capture_output=True, text=True, timeout=15)
        require(result.returncode == 0, 'Requested revision lacks ' + path)
        return json.loads(result.stdout)

    images = {}
    for name in OBSERVE.SERVICES:
        base = 'deploy/' + name + '/'
        value = read(base + 'image-' + architecture + '.json')['image']
        receipt = read(base + 'release-' + architecture + '.json')
        digest = value.get('digest', '')
        reference = 'ghcr.io/amovingman/helmsman-' + name + '@' + digest
        require(re.fullmatch(r'sha256:[0-9a-f]{64}', digest) and
                value == {'repository': 'ghcr.io/amovingman/helmsman-' + name, 'tag': '', 'digest': digest} and
                receipt.get('schemaVersion') == 1 and receipt.get('service') == name and
                receipt.get('platform') == 'linux/' + architecture and receipt.get('reference') == reference and
                re.fullmatch(r'sha256:[0-9a-f]{64}', receipt.get('configDigest', '')) and
                re.fullmatch(r'[0-9a-f]{40}', receipt.get('sourceGitSha', '')) and
                re.fullmatch(r'[0-9a-f]{64}', receipt.get('sourceFingerprint', '')) and
                re.fullmatch(r'[0-9a-f]{64}', receipt.get('verificationManifestSha256', '')),
                'Invalid or inconsistent committed image receipt: ' + name)
        images[name] = {key: receipt[key] for key in ('service', 'platform', 'reference', 'configDigest',
                        'sourceGitSha', 'sourceFingerprint', 'verificationManifestSha256')}
        images[name]['digest'] = digest
    return images


def validate_snapshot(apps, deployments, pods, images, revision, repo_url):
    require(OBSERVE.apps_ready(apps, revision, repo_url), 'Seven Applications must be Synced/Healthy at the expected SHA')
    require(len(deployments) == 6 and {obj['metadata']['name'] for obj in deployments} == set(images),
            'Expected exactly six application Deployments')
    identities = []
    for obj in deployments:
        name = obj['metadata']['name']
        image = images[name]
        containers = obj['spec']['template']['spec'].get('containers', [])
        desired = obj['spec'].get('replicas', 1)
        require(obj['metadata'].get('namespace') == 'helmsman' and not obj['metadata'].get('deletionTimestamp') and
                OBSERVE.deployment_ready(obj) and obj['status'].get('replicas') == desired and
                len(containers) == 1 and containers[0].get('name') == name and containers[0]['image'] == image['reference'],
                'Deployment rollout or image does not match Git: ' + name)
        selected = [pod for pod in pods if pod.get('metadata', {}).get('labels', {}).get('app.kubernetes.io/name') == name]
        require(len(selected) == desired, 'Expected all old pods gone and desired pods present: ' + name)
        observed = []
        for pod in selected:
            meta, spec, status = pod['metadata'], pod.get('spec', {}), pod.get('status', {})
            statuses = status.get('containerStatuses', [])
            pod_containers = spec.get('containers', [])
            require(meta.get('namespace') == 'helmsman' and not meta.get('deletionTimestamp') and
                    status.get('phase') == 'Running' and
                    any(c.get('type') == 'Ready' and c.get('status') == 'True' for c in status.get('conditions', [])) and
                    len(pod_containers) == 1 and pod_containers[0].get('name') == name and pod_containers[0]['image'] == image['reference'] and
                    len(statuses) == 1 and statuses[0].get('name') == name and statuses[0].get('ready') is True and
                    DEPLOY.pod_image_matches(statuses[0].get('imageID'), image),
                    'Pod readiness or runtime identity differs from Git: ' + name)
            observed.append({'name': meta['name'], 'imageID': statuses[0]['imageID'], 'ready': True})
        identities.append({'service': name, 'reference': image['reference'], 'configDigest': image['configDigest'],
                           'sourceGitSha': image['sourceGitSha'], 'pods': observed})
    return identities


def observe(runner, output, repo_url):
    apps = [a for a in runner.get('applications.argoproj.io', namespace='argocd')['items']
            if a['metadata']['name'] in OBSERVE.APP_NAMES]
    deployments = runner.get('deployments')['items']
    pods = runner.get('pods')['items']
    # Whitelist fields: never persist environments, Secret references, annotations,
    # auth data, container logs, or arbitrary status messages.
    snapshot = {'at': BOOT.now(), 'applications': [{
        'name': a['metadata']['name'], 'sourceMatchesExpected': a.get('spec', {}).get('source', {}).get('repoURL') == repo_url,
        'sync': {k: a.get('status', {}).get('sync', {}).get(k) for k in ('status', 'revision')},
        'health': a.get('status', {}).get('health', {}).get('status')} for a in apps],
        'deployments': [OBSERVE.deployment_snapshot(d) for d in deployments],
        'pods': [{'name': p['metadata']['name'], 'service': p['metadata'].get('labels', {}).get('app.kubernetes.io/name'),
                  'deleting': bool(p['metadata'].get('deletionTimestamp')), 'phase': p.get('status', {}).get('phase'),
                  'containers': [{k: c.get(k) for k in ('name', 'ready', 'imageID')}
                                 for c in p.get('status', {}).get('containerStatuses', [])]} for p in pods]}
    with (output / 'observations.jsonl').open('a') as stream:
        stream.write(json.dumps(snapshot) + '\n')
    return apps, deployments, pods


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True, help='Full deployment Git SHA to observe')
    parser.add_argument('--architecture', choices=('amd64', 'arm64'), default='amd64')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=240, help='Polling budget in seconds, 1–600; individual reads are bounded separately')
    args = parser.parse_args()
    require(not args.output.exists(), 'Use a fresh evidence directory; preserve earlier attempts')
    args.output.mkdir(parents=True)
    result = {'schemaVersion': 1, 'status': 'failed', 'startedAt': BOOT.now(),
              'deploymentGitSha': args.revision, 'architecture': args.architecture,
              'scope': 'Read-only published-image revision/readiness snapshot; not rollback, business-flow, or timing proof'}
    os.environ['PATH'] = str(ROOT / '.tools/platform/bin') + os.pathsep + os.environ.get('PATH', '')
    try:
        require(1 <= args.timeout <= 600, 'Timeout must be between 1 and 600 seconds')
        images = expected_images(ROOT, args.revision, args.architecture)
        OBSERVE.write_json(args.output / 'expected-images.json', images)
        active = json.loads((BOOT.STATE / 'active.json').read_text())
        require(active.get('imageMode') == 'published' and active.get('imageArchitecture') == args.architecture and
                active.get('targetRevision') == 'main' and active.get('repoURL') in {BOOT.GITHUB_REPO, OBSERVE.CLUSTER_REPO},
                'Requires a matching published-image activation; preserve the retained local-profile cluster')
        with BOOT.LOCAL.operation_lock():
            # owned_cluster can finish a pending creation; refuse that path here.
            owner_record = json.loads((BOOT.LOCAL.STATE / 'owner.json').read_text())
            require(owner_record.get('nodeId') and not owner_record.get('creationPending'), 'Cluster creation must already be complete')
            owner = BOOT.LOCAL.owned_cluster()
            require(active.get('ownerRunId') == owner['runId'] and active.get('nodeId') == owner['nodeId'], 'Activation ownership mismatch')
            require(BOOT.LOCAL.KUBECONFIG.is_file() and not BOOT.LOCAL.KUBECONFIG.stat().st_mode & 0o077,
                    'Expected private project kubeconfig (mode 0600)')
            runner = OBSERVE.Runner(args.output)
            namespace = runner.get('namespace', 'helmsman')
            require(namespace and namespace['metadata'].get('labels', {}).get('helmsman.dev/local-owner') == owner['runId'],
                    'Application namespace ownership mismatch')
            require(BOOT.native_architecture() == args.architecture, 'Native engine architecture differs from requested images')
            started = time.monotonic()
            while True:
                state = observe(runner, args.output, active['repoURL'])
                try:
                    identities = validate_snapshot(*state, images, args.revision, active['repoURL'])
                    break
                except OBSERVE.GitOpsError as error:
                    require(time.monotonic() - started < args.timeout, 'Observation timed out: ' + str(error))
                    time.sleep(2)
            result.update(status='passed', images=identities, applications=7, deployments=6,
                          cluster={'ownerRunId': owner['runId'], 'nodeId': owner['nodeId']})
    except Exception as error:
        result['error'] = OBSERVE.safe_text(error)
    finally:
        result['completedAt'] = BOOT.now()
        OBSERVE.write_json(args.output / 'result.json', result)
    require(result['status'] == 'passed', result.get('error', 'Release observation failed'))
    print('PASS: expected Git revision, seven healthy Applications, six ready published-image Deployments')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        print('FAIL: ' + OBSERVE.safe_text(error), file=sys.stderr)
        sys.exit(1)
