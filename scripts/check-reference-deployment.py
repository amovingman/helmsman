#!/usr/bin/env python3
"""Verify the exact reference-update commit on a fresh, native CI kind cluster.

The disposable HTTP Git fixture preserves the real pushed commit. ArgoCD polls
that commit, and kubelet pulls canonical private GHCR digests using a temporary
read-only Actions token. No long-lived registry key or manual image mutation.
"""
import argparse
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parent.parent


def module(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / file)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


UPDATE = module('reference_update', 'update-image-references.py')
BOOT = module('reference_bootstrap', 'bootstrap-argocd.py')
OBSERVE = module('reference_observer', 'test-gitops.py')
SECRET_NAME = 'helmsman-ghcr-pull'


def pod_image_matches(image_id, image):
    # CRI versions/runtimes expose a configuration ID or a resolved digest.
    # Bind either representation to the canonical reference/config pair, and
    # independently check the node's repoDigests and configuration below.
    # https://pkg.go.dev/k8s.io/cri-api/pkg/apis/runtime/v1#PullImageResponse
    if not isinstance(image_id, str):
        return False
    for prefix in ('containerd://', 'docker-pullable://', 'docker://'):
        image_id = image_id.removeprefix(prefix)
    return image_id in {image['configDigest'], image['digest'], image['reference']}


def validate_context(release, result, environment, revision):
    UPDATE.require(environment.get('GITHUB_ACTIONS') == 'true' and
                   environment.get('GITHUB_REPOSITORY') == 'amovingman/Helmsman' and
                   environment.get('GITHUB_REF') == 'refs/heads/main' and
                   environment.get('GITHUB_EVENT_NAME') in {'push', 'workflow_dispatch'},
                   'Published deployment verification requires trusted main CI')
    UPDATE.require(release['platform'] == 'linux/amd64' and
                   release['repositoryPrefix'] == 'ghcr.io/amovingman/helmsman',
                   'This gate requires the verified native AMD64 GHCR release')
    UPDATE.require(result.get('status') in {'passed', 'noop'} and
                   re.fullmatch(r'[a-f0-9]{40}', str(result.get('finalGitSha', ''))) is not None and
                   result['finalGitSha'] == revision and
                   result.get('sourceGitSha') == release['source']['gitSha'] and
                   result.get('sourceFingerprint') == release['source']['fingerprint'] and
                   set(result.get('services', [])) == set(UPDATE.SERVICES),
                   'Checkout must be the successful six-service updater commit')
    token, username = environment.get('GHCR_TOKEN', ''), environment.get('GHCR_USERNAME', '')
    UPDATE.require(token and not any(c.isspace() for c in token) and
                   re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,99}', username) is not None,
                   'A temporary read-only registry workflow token is required')


def validate_deployments(deployments, release):
    expected = {image['service']: image['reference'] for image in release['images']}
    UPDATE.require({obj['metadata']['name'] for obj in deployments} == set(expected) and len(deployments) == 6,
                   'Expected exactly six application Deployments')
    for obj in deployments:
        name = obj['metadata']['name']
        spec = obj['spec']['template']['spec']
        UPDATE.require(OBSERVE.deployment_ready(obj) and len(spec.get('containers', [])) == 1 and
                       spec['containers'][0]['image'] == expected[name] and
                       spec.get('imagePullSecrets') == [{'name': SECRET_NAME}],
                       'Deployment is not ready at its verified digest: ' + name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('release', 'verification', 'update-result', 'output'):
        parser.add_argument('--' + name, required=True, type=Path)
    args = parser.parse_args()
    output = UPDATE.fresh_output(args.output)
    result = {'schemaVersion': 1, 'status': 'failed', 'startedAt': BOOT.now(),
              'scope': 'Exact pushed commit, native AMD64 ArgoCD polling, six canonical digest pulls and business flow; no delivery timing SLO'}
    commands, environment = [], dict(os.environ)
    environment['PATH'] = str(ROOT / '.tools/platform/bin') + os.pathsep + environment.get('PATH', '')
    environment['KUBECONFIG'] = str(BOOT.LOCAL.KUBECONFIG)
    os.environ.update(PATH=environment['PATH'], KUBECONFIG=environment['KUBECONFIG'])

    def run(command, label, timeout=180):
        entry = {'command': command, 'startedAt': BOOT.now()}
        commands.append(entry)
        completed = subprocess.run(command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=timeout)
        entry.update(exitCode=completed.returncode, completedAt=BOOT.now())
        text = completed.stdout + completed.stderr
        for key in ('GHCR_TOKEN', 'DEMO_PASSWORD', 'AUTH_SIGNING_KEY'):
            if environment.get(key):
                text = text.replace(environment[key], '[REDACTED]')
        (output / (label + '.txt')).write_text(OBSERVE.safe_text(text))
        UPDATE.require(completed.returncode == 0, label + ' failed; see safe output')
        return completed.stdout.strip()

    try:
        release, manifest_hash = UPDATE.validate_proof(args.release, args.verification)
        updated = json.loads(args.update_result.read_bytes())
        revision = run(['git', 'rev-parse', 'HEAD'], 'checkout-sha')
        validate_context(release, updated, environment, revision)
        UPDATE.require(updated.get('verificationManifestSha256') == manifest_hash, 'Updater used a different release manifest')
        UPDATE.require(not run(['git', 'status', '--porcelain'], 'checkout-status'), 'Deployment checkout must be clean')
        UPDATE.require(UPDATE.build_inputs(ROOT)['fingerprint'] == release['source']['fingerprint'], 'Published production source is stale')
        UPDATE.require(not (BOOT.LOCAL.STATE / 'owner.json').exists() and not (BOOT.STATE / 'fixture.json').exists(),
                       'Use a fresh runner; existing cluster/fixture must be preserved')
        native = run(['docker', 'info', '--format', '{{.Architecture}}'], 'native-architecture')
        UPDATE.require(native in {'x86_64', 'amd64'}, 'Published AMD64 images require a native AMD64 engine')
        for image in release['images']:
            name = image['service']
            value = json.loads((ROOT / 'deploy' / name / 'image-amd64.json').read_bytes())
            receipt = json.loads((ROOT / 'deploy' / name / 'release-amd64.json').read_bytes())
            UPDATE.require(value == {'image': {'repository': release['repositoryPrefix'] + '-' + name, 'tag': '', 'digest': image['digest']}} and
                           receipt['reference'] == image['reference'] and receipt['sourceGitSha'] == release['source']['gitSha'] and
                           receipt['configDigest'] == image['configDigest'], 'Committed reference differs from verified publication: ' + name)
        result.update(deploymentGitSha=revision, imageSourceGitSha=release['source']['gitSha'], verificationManifestSha256=manifest_hash)
        run(['bash', 'scripts/local-cluster.sh', 'up'], 'local-bootstrap', 1500)
        owner = BOOT.LOCAL.owned_cluster()
        BOOT.require_application_namespace(owner)
        existing = BOOT.LOCAL.kube('get', 'secret', SECRET_NAME, '-n', 'helmsman', '--ignore-not-found', '-o', 'name')
        UPDATE.require(not existing.strip(), 'Refuse to replace an existing registry Secret')
        auth = base64.b64encode((environment['GHCR_USERNAME'] + ':' + environment['GHCR_TOKEN']).encode()).decode()
        dockerconfig = json.dumps({'auths': {'ghcr.io': {'auth': auth}}})
        secret = {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': SECRET_NAME, 'namespace': 'helmsman',
                  'labels': {'helmsman.dev/local-owner': owner['runId']}}, 'type': 'kubernetes.io/dockerconfigjson',
                  'stringData': {'.dockerconfigjson': dockerconfig}}
        # Private stdin: neither the token nor dockerconfig enters arguments/logs.
        BOOT.LOCAL.kube('create', '-f', '-', data=json.dumps(secret), private=True)
        run(['bash', 'scripts/bootstrap-argocd.sh', 'install', '--output', str(output / 'bootstrap-install')], 'argocd-install', 900)
        source = BOOT.STATE / ('source-reference-' + uuid.uuid4().hex)
        run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--no-local', '--', str(ROOT), str(source)], 'fixture-clone')
        run(['git', '-C', str(source), 'checkout', '-B', 'main', revision], 'fixture-exact-commit')
        run(['python3', 'scripts/gitops-fixture.py', 'start', '--source', str(source)], 'fixture-start', 900)
        run(['bash', 'scripts/bootstrap-argocd.sh', 'activate', '--repo-url', OBSERVE.CLUSTER_REPO,
             '--image-mode', 'published', '--image-pull-secret', SECRET_NAME,
             '--output', str(output / 'bootstrap-activate')], 'published-activate')
        runner = OBSERVE.Runner(output, timeout=480)
        runner.fixture = json.loads((BOOT.STATE / 'fixture.json').read_bytes())
        runner.repo = source
        runner.ownership()
        state = runner.wait('published-sync', lambda state: runner.ready(state, revision))
        validate_deployments(state['deployments'], release)
        pods = runner.get('pods')['items']
        identities = []
        for image in release['images']:
            name = image['service']
            selected = [pod for pod in pods if pod.get('metadata', {}).get('labels', {}).get('app.kubernetes.io/name') == name
                        and not pod.get('metadata', {}).get('deletionTimestamp')]
            UPDATE.require(selected, 'Missing running service pods: ' + name)
            statuses = []
            for pod in selected:
                containers = pod.get('status', {}).get('containerStatuses', [])
                UPDATE.require(len(containers) == 1 and containers[0].get('ready') is True and
                               pod['spec']['containers'][0]['image'] == image['reference'] and
                               pod_image_matches(containers[0].get('imageID'), image),
                               'Pod identity/readiness differs from canonical digest: ' + name)
                statuses.append({'name': pod['metadata']['name'], 'imageID': containers[0]['imageID'], 'ready': True})
            inspected = json.loads(BOOT.LOCAL.run(['docker', 'exec', 'helmsman-control-plane', 'crictl', 'inspecti', '-o', 'json', image['reference']]))
            identity = inspected['status']
            UPDATE.require(identity['id'] == image['configDigest'] and image['reference'] in identity.get('repoDigests', []),
                           'Node configuration/manifest digest differs from publication: ' + name)
            identities.append({'service': name, 'reference': image['reference'], 'configDigest': identity['id'], 'pods': statuses})
        result['images'] = identities
        credentials = json.loads((BOOT.LOCAL.STATE / 'credentials.json').read_bytes())
        environment.update({key: credentials[key] for key in ('DEMO_PASSWORD', 'AUTH_SIGNING_KEY')})
        run(['python3', 'scripts/verify-cluster.py', '--output', str(output / 'functional')], 'six-service-flow', 300)
        UPDATE.require(run(['git', 'rev-parse', 'HEAD'], 'final-checkout-sha') == revision and
                       not run(['git', 'status', '--porcelain'], 'final-checkout-status'), 'Deployment checkout changed during verification')
        result.update(status='passed', applications=7, deployments=6)
    except Exception as error:
        result['error'] = type(error).__name__ + ': ' + str(error)
    finally:
        result['completedAt'] = BOOT.now()
        (output / 'commands.json').write_text(json.dumps(commands, indent=2) + '\n')
        (output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    UPDATE.require(result['status'] == 'passed', result.get('error', 'Published deployment verification failed'))
    print('PASS: exact reference commit, six published digests and business flow')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('FAIL: ' + str(error), file=sys.stderr)
        sys.exit(1)
