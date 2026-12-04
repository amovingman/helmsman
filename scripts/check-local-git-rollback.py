#!/usr/bin/env python3
"""Verify a configuration release and actual Git revert on the owned local fixture.

Requires the retained fixture from check-gitops.py. Changes only its ignored
source clone and pushes only its recorded loopback HTTP remote. This does not
test published-image rollback, GitHub delivery, capacity or uninterrupted traffic.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('local_configuration_gitops', ROOT / 'scripts/test-gitops.py')
GITOPS = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(GITOPS)
VALUES = GITOPS.VALUES
require = GITOPS.require


def validate_loopback(value):
    require(isinstance(value, str) and value == value.strip() and not any(c.isspace() for c in value), 'Fixture origin must be canonical loopback HTTP')
    try:
        url = urlsplit(value)
        valid = (url.scheme == 'http' and url.hostname == '127.0.0.1' and url.port is not None and 1 <= url.port <= 65535
                 and url.username is None and url.password is None and url.path == '/helmsman.git'
                 and '?' not in value and '#' not in value)
    except ValueError:
        valid = False
    require(valid, 'Fixture origin must be canonical loopback HTTP without credentials, query or fragment')
    return value


def validate_target(repo, fixture, root=ROOT):
    source, state = repo.resolve(), (root / '.cache/helmsman-gitops').resolve()
    require(source != state and source.is_relative_to(state), 'Only an owned ignored fixture source is allowed')
    validate_loopback(fixture['hostRepoURL'])
    GITOPS.validate_fixture_paths(source, fixture, root)
    return source


class SafeRunner(GITOPS.Runner):
    def __init__(self, output, environment, private_values):
        super().__init__(output)
        self.env = {key: value for key, value in environment.items() if not key.startswith('GIT_')}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
        self.private_values = {value for value in private_values if value}

    def safe(self, value):
        value = str(value)
        for private in sorted(self.private_values, key=len, reverse=True):value = value.replace(private, '[REDACTED]')
        return GITOPS.safe_text(value)

    def redact(self, value):
        if isinstance(value, str):return self.safe(value)
        if isinstance(value, list):return [self.redact(item) for item in value]
        if isinstance(value, dict):return {key: self.redact(item) for key, item in value.items()}
        return value

    def write(self, name, value):
        (self.output / name).write_text(json.dumps(self.redact(value), indent=2) + '\n')

    def snapshot(self):
        state = super().snapshot()
        # The shared wait() writes self.latest itself; sanitize before that write.
        self.latest = self.redact(self.latest)
        return state

    def run_command(self, command, timeout=60, label=None):
        record = {'at': GITOPS.now(), 'command': [self.safe(part) for part in command]}
        try:
            result = subprocess.run(command, cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=timeout)
            record['exitCode'] = result.returncode
            stdout, stderr = result.stdout, result.stderr
        except subprocess.TimeoutExpired as error:
            def text(value):return value.decode(errors='replace') if isinstance(value, bytes) else value or ''
            stdout, stderr = text(error.stdout), text(error.stderr)
            record.update(exitCode=None, timedOut=True)
        except OSError as error:
            stdout, stderr = '', ''
            record.update(exitCode=None, errorType=type(error).__name__)
        record['completedAt'] = GITOPS.now()
        if label:(self.output / (label + '.txt')).write_text(self.safe(stdout + stderr))
        if stderr and record['exitCode'] != 0:record['safeError'] = self.safe(stderr[-1600:])
        with (self.output / 'commands.jsonl').open('a') as stream:stream.write(json.dumps(record) + '\n')
        require(record['exitCode'] == 0, (label or Path(command[0]).name) + ' failed; see safe command evidence')
        return stdout

    def command(self, command, timeout=60):
        return self.run_command(command, timeout)

    def git(self, *args):
        # No inherited Git metadata paths, credential helpers, hooks, HTTP
        # redirects or proxies can redirect this fixture operation elsewhere.
        return self.command(['git', '-c', 'http.proxy=', '-c', 'http.followRedirects=false', '-c', 'credential.helper=',
                             '-c', 'core.hooksPath=' + os.devnull, '-c', 'commit.gpgsign=false',
                             '-c', 'protocol.allow=never', '-c', 'protocol.http.allow=always', '-C', str(self.repo), *args])


def prepare_release(runner, baseline):
    require(runner.git('rev-parse', 'HEAD').strip() == baseline, 'Fixture HEAD changed after baseline verification')
    require(not runner.git('status', '--porcelain').strip(), 'Fixture must remain clean before the configuration release')
    values = runner.repo / VALUES
    require(not values.is_symlink() and values.resolve().is_relative_to(runner.repo.resolve()), 'Allowed values file must stay inside the fixture source')
    content = values.read_text()
    require(re.search(r'(?m)^gatewayReadHeaderTimeout: 5s$', content), 'Expected the recorded 5s configuration baseline')
    values.write_text(GITOPS.timeout_values(content, '6s'))
    require(runner.git('diff', '--name-only').splitlines() == [str(VALUES)], 'Configuration release must change only the allowed path')


def prepare_revert(runner, baseline, release):
    require(all(re.fullmatch('[0-9a-f]{40}', value) for value in (baseline, release)), 'Expected full Git SHAs')
    require(runner.git('rev-parse', 'HEAD').strip() == release, 'Fixture HEAD must remain the release commit')
    require(not runner.git('status', '--porcelain').strip(), 'Fixture must be clean before Git revert')
    parents = runner.git('rev-list', '--parents', '-n', '1', release).split()
    require(parents == [release, baseline], 'Release must have exactly the baseline as its sole parent')
    changed = runner.git('diff', '--name-only', baseline, release).splitlines()
    require(changed == [str(VALUES)], 'Release must change only the allowed path')
    baseline_tree = runner.git('rev-parse', baseline + '^{tree}').strip()
    runner.git('revert', '--no-commit', release)
    staged = runner.git('diff', '--cached', '--name-only').splitlines()
    require(staged == [str(VALUES)] and not runner.git('diff', '--name-only').strip(), 'Git revert must stage only the allowed path')
    reverted_tree = runner.git('write-tree').strip()
    require(reverted_tree == baseline_tree, 'Git revert must restore the exact baseline tree')
    return {'revertedCommit': release, 'baselineTree': baseline_tree, 'revertedIndexTree': reverted_tree, 'changedPaths': staged}


def image_identity(state, pods):
    deployments = state['deployments']
    require(len(deployments) == 6 and {d['metadata']['name'] for d in deployments} == set(GITOPS.SERVICES), 'Expected six application Deployments')
    expected = {}
    for deployment in deployments:
        name = deployment['metadata']['name'];containers = deployment['spec']['template']['spec']['containers']
        require(len(containers) == 1 and containers[0]['name'] == name, 'Unexpected Deployment containers')
        expected[name] = containers[0]['image']
    require(len(pods) == 7 and len({pod['metadata']['name'] for pod in pods}) == 7, 'Expected a settled seven-pod baseline')
    counts, digests, records = {name: 0 for name in expected}, {name: set() for name in expected}, []
    for pod in pods:
        meta, status = pod['metadata'], pod['status'];name = meta.get('labels', {}).get('app.kubernetes.io/name')
        require(name in expected and not meta.get('deletionTimestamp') and status.get('phase') == 'Running', 'Unexpected or draining application pod')
        containers = status.get('containerStatuses', []);spec = pod['spec']['containers']
        require(len(containers) == len(spec) == 1 and containers[0]['name'] == spec[0]['name'] == name and
                containers[0].get('ready') is True and spec[0]['image'] == expected[name], 'Pod readiness/reference differs from expected image')
        raw = containers[0].get('imageID', '');match = re.search(r'(?:^|@|://)(sha256:[0-9a-f]{64})$', raw)
        require(match is not None, 'Runtime must report a canonical immutable image ID')
        counts[name] += 1;digests[name].add(match[1])
        records.append({'name': meta['name'], 'service': name, 'declaredImage': spec[0]['image'], 'imageID': raw, 'canonicalDigest': match[1], 'ready': True})
    require(all(counts[name] == (2 if name == 'gateway' else 1) and len(digests[name]) == 1 for name in expected), 'Replica runtime image identities must agree')
    return {name: {'declaredImage': expected[name], 'canonicalRuntimeDigest': next(iter(digests[name]))} for name in sorted(expected)}, records


def checksums(state):
    result = {d['metadata']['name']: GITOPS.deployment_snapshot(d)['checksum'] for d in state['deployments']}
    require(set(result) == set(GITOPS.SERVICES) and all(isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) for value in result.values()), 'Expected all six ConfigMap checksums')
    return result


def business(runner, label):
    output = runner.output / (label + '-functional')
    require(not output.exists(), 'Business evidence must be fresh')
    runner.run_command([sys.executable, str(ROOT / 'scripts/verify-cluster.py'), '--output', str(output)], 300, label + '-business')
    result = json.loads((output / 'result.json').read_text())
    require(result.get('status') == 'passed' and not result.get('cleanupFailures'), label + ' strict business suite did not pass')
    return {'status': result['status'], 'startedAt': result['startedAt'], 'completedAt': result['completedAt'],
            'evidence': output.name + '/result.json', 'invocations': 1}


def stage(runner, label, revision, timeout, *, baseline_checksums=None, baseline_images=None):
    runner.ownership();runner.check_origin()
    def desired(state):
        if not runner.ready(state, revision) or (state['maps'].get('gateway') or {}).get('data', {}).get('READ_HEADER_TIMEOUT') != timeout:return False
        gateway = next(app for app in state['apps'] if app['metadata']['name'] == 'helmsman-gateway')
        if GITOPS.helm_parameter(gateway, 'config.READ_HEADER_TIMEOUT') != timeout:return False
        current = checksums(state)
        if baseline_checksums is not None:
            if timeout == '5s':return current == baseline_checksums
            return current['gateway'] != baseline_checksums['gateway'] and all(current[name] == baseline_checksums[name] for name in current if name != 'gateway')
        return True
    state = runner.wait(label + '-reconciled', desired)
    suite = business(runner, label)
    runner.ownership()
    state = runner.snapshot()
    require(desired(state), 'Desired Git/configuration state changed during the business suite')
    identity, pods = image_identity(state, runner.get('pods')['items'])
    require(baseline_images is None or identity == baseline_images, 'Configuration release/revert changed application runtime images')
    runner.write(label + '-verified-state.json', runner.latest)
    result = {'status': 'passed', 'observedAt': GITOPS.now(), 'gitSha': revision, 'readHeaderTimeout': timeout,
              'checksums': checksums(state), 'canonicalImages': identity, 'runtimePods': pods,
              'business': suite, 'applicationCount': len(state['apps']), 'deploymentCount': len(state['deployments'])}
    runner.write(label + '.json', result)
    return result


def execute(runner, repo, result):
    baseline = runner.preflight(repo)
    values = runner.repo / VALUES
    require(not values.is_symlink() and values.resolve().is_relative_to(runner.repo.resolve()), 'Allowed values file must stay inside the fixture source')
    baseline_tree = runner.git('rev-parse', 'HEAD^{tree}').strip()
    result.update(baselineGitSha=baseline, baselineTree=baseline_tree,
                  baselineCommitAt=runner.git('show', '-s', '--format=%cI', baseline).strip())
    result['nodes'] = [{'name': node['metadata']['name'], 'architecture': node['status']['nodeInfo']['architecture'],
                        'kubeletVersion': node['status']['nodeInfo']['kubeletVersion'], 'capacity': node['status']['capacity']}
                       for node in runner.get('nodes', namespace='default')['items']]
    before = stage(runner, 'baseline', baseline, '5s');result['verifiedStages'].append(before)
    prepare_release(runner, baseline)
    release, _ = runner.commit_push('test: release local gateway header timeout 6s', [VALUES])
    result.update(releaseGitSha=release, releaseCommitAt=runner.git('show', '-s', '--format=%cI', release).strip())
    released = stage(runner, 'release', release, '6s', baseline_checksums=before['checksums'], baseline_images=before['canonicalImages'])
    result['verifiedStages'].append(released)
    runner.ownership();runner.check_origin()
    proof = prepare_revert(runner, baseline, release);runner.write('git-revert-proof.json', proof)
    rollback, _ = runner.commit_push('Revert local gateway header timeout release ' + release, [VALUES])
    require(rollback not in {baseline, release} and runner.git('rev-parse', rollback + '^').strip() == release and
            runner.git('rev-parse', rollback + '^{tree}').strip() == baseline_tree, 'Committed Git revert must exactly restore baseline tree')
    result.update(rollbackGitSha=rollback, rollbackCommitAt=runner.git('show', '-s', '--format=%cI', rollback).strip(), gitRevert=proof)
    restored = stage(runner, 'rollback', rollback, '5s', baseline_checksums=before['checksums'], baseline_images=before['canonicalImages'])
    result['verifiedStages'].append(restored)
    require(not runner.git('status', '--porcelain').strip(), 'Fixture source must finish clean')
    result.update(status='passed', exactBaselineTreeRestored=True, allCanonicalRuntimeImagesUnchanged=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True, type=Path, help='Owned ignored fixture source, never the real checkout')
    parser.add_argument('--output', required=True, type=Path, help='Fresh evidence directory')
    args = parser.parse_args();output = args.output.resolve()
    require(not output.exists(), 'Evidence output must be fresh');output.mkdir(parents=True)
    result = {'status': 'failed', 'startedAt': GITOPS.now(), 'verifiedStages': [],
              'scope': 'Local configuration release 5s -> 6s -> actual Git revert to 5s on owned smart-HTTP fixture',
              'limitations': ['No published-image rollback or GitHub remote mutation', 'No uninterrupted-traffic or capacity measurement',
                              'Full fixture business suite runs once per stage and performs normal process-local order writes']}
    environment = dict(os.environ, PATH=str(ROOT / '.tools/platform/bin') + os.pathsep + os.environ.get('PATH', ''), KUBECONFIG=str(GITOPS.LOCAL.KUBECONFIG))
    os.environ.update(PATH=environment['PATH'], KUBECONFIG=environment['KUBECONFIG'])
    runner = SafeRunner(output, environment, set())
    try:
        fixture = json.loads((ROOT / '.cache/helmsman-gitops/fixture.json').read_text())
        repo = validate_target(args.repo, fixture)
        private_file = GITOPS.LOCAL.STATE / 'credentials.json'
        require(private_file.is_file() and not private_file.is_symlink() and private_file.resolve().is_relative_to(GITOPS.LOCAL.STATE.resolve())
                and not private_file.stat().st_mode & 0o077, 'Expected existing private fixture credentials')
        credentials = json.loads(private_file.read_text())
        require(all(isinstance(credentials.get(key), str) and credentials[key] for key in ('DEMO_PASSWORD', 'AUTH_SIGNING_KEY')), 'Existing fixture credentials are incomplete')
        runner.env.update({key: credentials[key] for key in ('DEMO_PASSWORD', 'AUTH_SIGNING_KEY')})
        runner.private_values.update(credentials[key] for key in ('DEMO_PASSWORD', 'AUTH_SIGNING_KEY'))
        result['scriptSha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        with GITOPS.LOCAL.operation_lock():execute(runner, repo, result)
    except Exception as error:
        result.update(error=runner.safe(type(error).__name__ + ': ' + str(error)),
                      note='Failed stages and fixture Git changes are preserved; no hidden rollback, cleanup or manual Argo sync')
    finally:
        result.update(completedAt=GITOPS.now(), reconciliationStages=runner.stages)
        runner.write('result.json', result)
    if result['status'] != 'passed':print('FAIL: ' + result['error'], file=sys.stderr);return 1
    print('PASS: three local configuration release/revert stages; no published-image rollback claim')
    return 0


if __name__ == '__main__':sys.exit(main())
