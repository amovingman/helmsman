#!/usr/bin/env python3
"""Exercise real concurrent Git updates in isolated local bare repositories.

The candidate release and pull proof are synthetic fixtures derived from saved
publishing evidence. This verifies Git behavior, never image publication/pulls.
No user checkout, external remote, container engine, or cluster is mutated.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fnmatch
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import threading
import uuid

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('reference_race_updater', ROOT / 'scripts/update-image-references.py')
UPDATE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(UPDATE)
EVIDENCE = ROOT / 'docs/evidence/2026-11-25-image-publishing/ghcr'


def now():
    return datetime.now(timezone.utc).isoformat()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')


def summary(report):
    """Reports contain no auth; omit the machine-specific work-clone path."""
    return {key: value for key, value in report.items() if key != 'workClone'}


def clone_source(git, source, destination, revision):
    # Actions PR checkouts can be detached merge HEADs with no local main ref.
    # Copy independent objects, then name only the fixture's branch main at the
    # captured checkout SHA so the PR merge, rather than old upstream main, runs.
    git.run(None, 'clone', '--no-local', '--no-checkout', '--', str(source), str(destination))
    git.run(destination, 'checkout', '-B', 'main', revision)


def run(output):
    output = UPDATE.fresh_output(output)
    report = {'schemaVersion': 1, 'status': 'failed', 'startedAt': now(),
              'scope': 'real local Git operations with synthetic image-release and pull-proof fixtures; no image runtime claim',
              'checks': {}}
    identity = uuid.uuid4().hex
    work = ROOT / '.cache/helmsman-reference-tests' / identity
    work.mkdir(parents=True)
    git = UPDATE.Git(UPDATE.git_environment('fixture', ''))
    seed, remote = work / 'seed', work / 'origin.git'
    check = report['checks']

    def commit(repo, message, paths):
        git.run(repo, 'add', '--', *paths)
        git.run(repo, 'commit', '-m', message)
        return git.text(repo, 'rev-parse', 'HEAD')

    def push_human():
        git.run(seed, 'push', 'origin', 'HEAD:refs/heads/main')

    def candidate(name, revision):
        # Keep identities from the recorded six-image manifest while binding a
        # synthetic source/tag/proof to this disposable Git history. These are
        # not assertions that images were built from the fixture revision.
        release = json.loads((EVIDENCE / 'publish/release.json').read_bytes())
        proof = json.loads((EVIDENCE / 'pull/verification/result.json').read_bytes())
        inputs = UPDATE.build_inputs(seed)
        source = {'gitSha': revision, 'dirty': False, **inputs}
        release.update(source=source, buildInputs={'revision': revision, **inputs},
                       tag='sha-' + revision + '-amd64')
        for image in release['images']:
            image['tagReference'] = image['repository'] + ':' + release['tag']
            if name != 'initial-candidate':
                # A new OCI revision label changes the real image identities.
                # Model those changes with explicit synthetic fixture digests.
                image['digest'] = 'sha256:' + hashlib.sha256((revision + image['service']).encode()).hexdigest()
                image['configDigest'] = 'sha256:' + hashlib.sha256((revision + image['service'] + 'config').encode()).hexdigest()
                image['buildImageId'] = image['configDigest']
                image['reference'] = image['repository'] + '@' + image['digest']
        for verified in proof['verifiedImages']:
            image = next(item for item in release['images'] if item['service'] == verified['service'])
            verified.update(reference=image['reference'], repositoryDigest=image['reference'],
                            configDigest=image['configDigest'], id=image['configDigest'])
        proof['initiallyAbsentReferences'] = [image['reference'] for image in release['images']]
        release_path = work / name / 'release.json'
        proof_path = work / name / 'proof.json'
        write_json(release_path, release)
        proof.update(source=source, tag=release['tag'],
                     manifestSha256=hashlib.sha256(release_path.read_bytes()).hexdigest())
        proof.pop('manifest', None)
        write_json(proof_path, proof)
        UPDATE.validate_proof(release_path, proof_path)
        return release_path, proof_path, release

    def update(name, release_path, proof_path, services, callback=None):
        return UPDATE.run_update(release_path, proof_path, services=services,
                                 output=work / ('update-' + name), remote=str(remote),
                                 mode='fixture', on_prepared=callback)

    def expect_failure(name, release_path, proof_path, services, expected, callback=None):
        before = git.text(None, '--git-dir', str(remote), 'rev-parse', 'refs/heads/main')
        try:
            update(name, release_path, proof_path, services, callback)
        except UPDATE.UpdateError:
            result = json.loads((work / ('update-' + name) / 'result.json').read_bytes())
        else:
            raise RuntimeError(name + ' unexpectedly succeeded')
        require(result['status'] == 'failed' and expected in result.get('error', ''),
                name + ' did not fail at its intended guard')
        after = git.text(None, '--git-dir', str(remote), 'rev-parse', 'refs/heads/main')
        require(before == after, name + ' changed remote main despite failure')
        return summary(result)

    try:
        report['gitVersion'] = git.text(None, '--version')
        report['harnessSourceGitSha'] = git.text(ROOT, 'rev-parse', 'HEAD')
        report['harnessSha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        require(git.text(ROOT, 'rev-parse', '--is-shallow-repository') == 'false',
                'Concurrency fixtures require complete Git history; use checkout fetch-depth: 0')
        clone_source(git, ROOT, seed, report['harnessSourceGitSha'])
        for service in UPDATE.SERVICES:
            for kind in ('image', 'release'):
                path = seed / 'deploy' / service / (kind + '-amd64.json')
                if path.exists():
                    path.unlink()
        # Even when no overlays exist yet, a fixture source revision is explicit.
        git.run(seed, 'add', '--', 'deploy')
        git.run(seed, 'commit', '--allow-empty', '-m', 'test: seed isolated reference update history')
        source_sha = git.text(seed, 'rev-parse', 'HEAD')
        git.run(None, 'init', '--bare', '--initial-branch=main', str(remote))
        git.run(seed, 'remote', 'set-url', 'origin', str(remote))
        push_human()
        release_path, proof_path, release = candidate('initial-candidate', source_sha)
        report['fixtureSourceGitSha'] = source_sha
        report['syntheticManifestSha256'] = hashlib.sha256(release_path.read_bytes()).hexdigest()

        human_path = 'deploy/gateway/values.yaml'
        human_marker = '# concurrent human configuration change retained by the Git retry test\n'
        bases, lock = {}, threading.Lock()

        def human_commit():
            path = seed / human_path
            path.write_text(path.read_text() + '\n' + human_marker)
            commit(seed, 'test: concurrent human configuration update', [human_path])
            push_human()

        barrier = threading.Barrier(2, action=human_commit, timeout=60)

        def prepared(service):
            def callback(attempt, repo, base):
                if attempt == 1:
                    with lock:
                        bases[service] = base
                    barrier.wait()
            return callback

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = {service: executor.submit(update, service, release_path, proof_path,
                                                [service], prepared(service))
                       for service in ('gateway', 'orders')}
            results = {service: future.result(timeout=180) for service, future in futures.items()}
        require(set(bases.values()) == {source_sha}, 'Concurrent writers did not start from the same Git base')
        require(all(result['status'] == 'passed' and len(result['attempts']) >= 2 and
                    result['attempts'][0]['pushResult'] == 'rejected' for result in results.values()),
                'Competing writers did not retry after the real concurrent push rejection')
        final_sha = git.text(None, '--git-dir', str(remote), 'rev-parse', 'refs/heads/main')
        images = {image['service']: image for image in release['images']}
        for service in ('gateway', 'orders'):
            raw = git.text(None, '--git-dir', str(remote), 'show',
                           'main:deploy/' + service + '/image-amd64.json')
            value = json.loads(raw)['image']
            require(value['digest'] == images[service]['digest'] and value['tag'] == '',
                    'A concurrent service image reference was lost')
        retained = git.text(None, '--git-dir', str(remote), 'show', 'main:' + human_path)
        require(human_marker.strip() in retained, 'Concurrent human configuration was lost')
        check['concurrentUpdates'] = {'status': 'passed', 'initialBaseGitSha': source_sha,
                                      'finalGitSha': final_sha, 'humanChangeRetained': True,
                                      'writers': {service: summary(value) for service, value in results.items()}}

        noop = update('idempotent', release_path, proof_path, ['gateway', 'orders'])
        require(noop['status'] == 'noop' and noop['finalGitSha'] == final_sha and
                git.text(None, '--git-dir', str(remote), 'rev-parse', 'refs/heads/main') == final_sha,
                'Idempotent rerun created a commit')
        check['idempotence'] = summary(noop)

        hook = remote / 'hooks/pre-receive'
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text('#!/bin/sh\ncat >/dev/null\necho rejected >>"$(git rev-parse --git-dir)/rejection-count"\nexit 1\n')
        hook.chmod(0o700)

        def enable_owned_receive_hook(attempt, repo, base):
            # The updater intentionally disables client hooks. A local Git
            # transport inherits that setting, unlike a real remote server.
            # Clear its config count only for this owned receive-pack process.
            git.run(repo, 'config', 'remote.origin.receivepack', 'env GIT_CONFIG_COUNT=0 git-receive-pack')

        rejected = expect_failure('policy-rejected', release_path, proof_path, ['auth'],
                                  'Push rejected by policy', enable_owned_receive_hook)
        require(len(rejected['attempts']) == 1, 'A policy rejection was retried')
        require((remote / 'rejection-count').read_text().splitlines() == ['rejected'],
                'The rejecting bare-server hook did not run exactly once')
        check['policyRejection'] = rejected
        hook.unlink()

        # Make a real production input change: the old candidate must now fail.
        git.run(seed, 'fetch', 'origin', 'main')
        git.run(seed, 'reset', '--hard', 'origin/main')
        source_path = 'services/gateway/main.go'
        before_source = (seed / source_path).read_bytes()
        (seed / source_path).write_bytes(before_source + b'\n// isolated reference-update stale-source fixture\n')
        newer_sha = commit(seed, 'test: advance production source', [source_path])
        push_human()
        check['staleBuildInputs'] = expect_failure('stale-inputs', release_path, proof_path,
                                                  ['gateway'], 'build inputs are stale')
        newer_release, newer_proof, _ = candidate('newer-candidate', newer_sha)
        newest = update('newer-source', newer_release, newer_proof, ['gateway'])
        require(newest['status'] == 'passed', 'New source candidate was not accepted')
        git.run(seed, 'fetch', 'origin', 'main')
        git.run(seed, 'reset', '--hard', 'origin/main')
        (seed / source_path).write_bytes(before_source)
        commit(seed, 'test: restore old source tree without resetting receipt history', [source_path])
        push_human()
        check['staleServiceReceipt'] = expect_failure('stale-receipt', release_path, proof_path,
                                                       ['gateway'], 'Stale or incomparable source release')

        # Evaluate the actual Images path filters against the actual deploy-only
        # fixture commit changes; no GitHub event is synthesized or dispatched.
        workflow = json.loads(subprocess.check_output([
            'ruby', '-ryaml', '-rjson', '-e',
            'puts JSON.generate(YAML.load_file(ARGV[0], aliases: true))',
            str(ROOT / '.github/workflow-examples/images.yml')], text=True))
        patterns = workflow['on']['push']['paths']
        changes = git.text(None, '--git-dir', str(remote), 'diff', '--name-only', source_sha, final_sha).splitlines()
        require(changes and all(path.startswith('deploy/') for path in changes),
                'Concurrent fixture commits were not deployment-only changes')
        require(not any(fnmatch.fnmatchcase(path, pattern) for path in changes for pattern in patterns),
                'Actual deployment-only commits would retrigger image publishing')
        require(any(fnmatch.fnmatchcase('services/gateway/main.go', pattern) for pattern in patterns),
                'A real production source change would not trigger image publishing')
        check['ciLoopPathFilter'] = {'status': 'passed', 'actualChangedPaths': changes,
                                     'imagesWorkflowEligible': False, 'productionSourceEligible': True,
                                     'workflowSha256': hashlib.sha256((ROOT / '.github/workflow-examples/images.yml').read_bytes()).hexdigest(),
                                     'githubTokenPushSuppression': 'official GitHub behavior; requires live workflow observation separately'}
        report.update(status='passed', completedAt=now())
    except Exception as error:
        report.update(error=str(error) if isinstance(error, (UPDATE.UpdateError, RuntimeError))
                      else 'Reference concurrency check failed (' + type(error).__name__ + ')', completedAt=now())
        write_json(output / 'result.json', report)
        raise
    write_json(output / 'result.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / '.cache/reference-concurrency')
    args = parser.parse_args()
    try:
        result = run(args.output)
    except Exception:
        print('FAIL: reference concurrency check; inspect ' + str(args.output / 'result.json'), file=sys.stderr)
        return 1
    print('PASS: concurrent references and human change, retries, idempotence, policy rejection, stale-source guards, CI path filters; ' + str(args.output / 'result.json'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
