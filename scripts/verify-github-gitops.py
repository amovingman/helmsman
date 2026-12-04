#!/usr/bin/env python3
"""Verify the published GitHub revision and live self-healing without manual sync."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parent.parent


def module(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / file)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


BOOT = module('github_verify_bootstrap', 'bootstrap-argocd.py')
TEST = module('github_verify_test', 'test-gitops.py')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True, help='Full published main SHA')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--check-drift', action='store_true', help='Correct one deliberate gateway replica change from 2 to 1')
    args = parser.parse_args()
    BOOT.require(re.fullmatch('[0-9a-f]{40}', args.revision), 'Expected full Git commit SHA')
    BOOT.require(not args.output.exists(), 'Use a fresh evidence directory')
    args.output.mkdir(parents=True)
    os.environ['PATH'] = str(ROOT / '.tools/platform/bin') + os.pathsep + os.environ.get('PATH', '')
    os.environ['KUBECONFIG'] = str(BOOT.LOCAL.KUBECONFIG)
    result = {'status': 'failed', 'startedAt': BOOT.now(), 'publishedRevision': args.revision,
              'scope': 'private GitHub source verification and optional local live drift repair; no delivery timing SLO'}
    runner = TEST.Runner(args.output)
    try:
        with BOOT.LOCAL.operation_lock():
            owner = BOOT.LOCAL.owned_cluster()
            BOOT.require_application_namespace(owner)
            active = json.loads((BOOT.STATE / 'active.json').read_text())
            BOOT.require(active['repoURL'] == BOOT.GITHUB_REPO and active['ownerRunId'] == owner['runId'] and active['nodeId'] == owner['nodeId'], 'Expected owned GitHub activation')
            runner.fixture = {'ownerRunId': owner['runId'], 'nodeId': owner['nodeId'], 'engineId': owner['engineId'], 'clusterRepoURL': BOOT.GITHUB_REPO}
            runner.wait('01-github-source', lambda state: runner.ready(state, args.revision))
            # Retire the temporary fixture trust only after every child has moved.
            BOOT.LOCAL.kube('apply', '-f', 'deploy/argocd/projects.yaml', log=args.output / 'github-only-projects.txt')
            for project in BOOT.yaml_documents(ROOT / 'deploy/argocd/projects.yaml'):
                actual = json.loads(BOOT.LOCAL.kube('get', 'appproject', project['metadata']['name'], '-n', 'argocd', '-o', 'json'))
                BOOT.require(actual['spec']['sourceRepos'] == [BOOT.GITHUB_REPO], 'Temporary fixture repository authorization remains')
            if args.check_drift:
                started = time.monotonic()
                runner.mutate('deployment', 'gateway', 'patch', [{'op': 'test', 'path': '/spec/replicas', 'value': 2}, {'op': 'replace', 'path': '/spec/replicas', 'value': 1}])
                runner.wait('02-github-drift-repair', lambda state: runner.ready(state, args.revision) and next(item for item in state['deployments'] if item['metadata']['name'] == 'gateway')['spec']['replicas'] == 2, started)
            result.update(status='passed', applicationDeployments=6, applications=7, fixtureSourceAuthorizationRemoved=True, driftChecked=args.check_drift)
    except Exception as error:
        result['error'] = TEST.safe_text(error)
    finally:
        result.update(completedAt=BOOT.now(), stages=runner.stages)
        (args.output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    BOOT.require(result['status'] == 'passed', result.get('error', 'GitHub verification failed'))
    print('PASS: private GitHub revision, seven Applications and six Deployments' + ('; automatic drift repair' if args.check_drift else ''))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print('FAIL: ' + str(error), file=sys.stderr)
        sys.exit(1)
