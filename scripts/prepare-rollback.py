#!/usr/bin/env python3
"""Prepare an unpushed image-reference revert in a fresh isolated local clone.

This rehearses real Git restoration, not live ArgoCD or business recovery.
The source checkout, its remotes, credentials, and cluster are never changed.
"""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('rollback_release_verifier', ROOT / 'scripts/verify-release.py')
VERIFY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFY)
require = VERIFY.require


def now():
    return datetime.now(timezone.utc).isoformat()


def prepare(root, deployment, base, output):
    root, output = Path(root).resolve(), Path(output).resolve()
    require(not output.exists(), 'Use a fresh output directory; preserve prior attempts')
    output.mkdir(parents=True)
    result = {'schemaVersion': 1, 'status': 'failed', 'startedAt': now(), 'pushed': False,
              'deploymentGitSha': deployment, 'baseGitSha': base,
              'scope': 'Isolated real Git revert preparation only; no runtime rollback or business-health proof'}
    commands = []
    environment = {key: value for key, value in os.environ.items() if key in {'PATH', 'TMPDIR', 'LANG', 'LC_ALL'}}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null', GIT_TERMINAL_PROMPT='0',
                       GIT_AUTHOR_NAME='Helmsman Rollback Rehearsal', GIT_AUTHOR_EMAIL='rollback@example.invalid',
                       GIT_COMMITTER_NAME='Helmsman Rollback Rehearsal', GIT_COMMITTER_EMAIL='rollback@example.invalid')

    def git(repo, *args):
        command = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false',
                   '-c', 'credential.helper=', '-c', 'init.templateDir=', '-c', 'protocol.ext.allow=never',
                   '-C', str(repo), *args]
        completed = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=90)
        commands.append({'at': now(), 'arguments': list(args), 'exitCode': completed.returncode})
        require(completed.returncode == 0, 'Git operation failed: ' + args[0] + '; inspect the retained isolated clone')
        return completed.stdout.strip()

    def images(repo, revision):
        # Read only the selected, validated JSON objects through the same clean
        # Git environment as the revert; ambient Git overrides cannot redirect it.
        values = {}
        for name in VERIFY.OBSERVE.SERVICES:
            value = json.loads(git(repo, 'show', revision + ':deploy/' + name + '/image-amd64.json'))['image']
            receipt = json.loads(git(repo, 'show', revision + ':deploy/' + name + '/release-amd64.json'))
            digest = value.get('digest', '')
            reference = 'ghcr.io/amovingman/helmsman-' + name + '@' + digest
            require(value == {'repository': 'ghcr.io/amovingman/helmsman-' + name, 'tag': '', 'digest': digest} and
                    re.fullmatch(r'sha256:[0-9a-f]{64}', digest) and receipt.get('reference') == reference and
                    receipt.get('service') == name and receipt.get('schemaVersion') == 1 and
                    receipt.get('platform') == 'linux/amd64' and
                    re.fullmatch(r'sha256:[0-9a-f]{64}', receipt.get('configDigest', '')) and
                    re.fullmatch(r'[0-9a-f]{40}', receipt.get('sourceGitSha', '')),
                    'Invalid published AMD64 image/receipt: ' + name)
            values[name] = {key: receipt[key] for key in ('reference', 'configDigest', 'sourceGitSha')}
        return values

    try:
        require(all(re.fullmatch(r'[0-9a-f]{40}', sha) for sha in (deployment, base)), 'Use full Git commit SHAs')
        require(git(root, 'rev-parse', '--show-toplevel') == str(root), 'Source must be its own Git checkout root')
        require(git(root, 'rev-parse', '--is-shallow-repository') == 'false', 'Full Git history is required')
        parents = git(root, 'rev-list', '--parents', '-n', '1', deployment).split()
        require(len(parents) == 2, 'Deployment reference must be a single-parent commit')
        parent = parents[1]
        git(root, 'merge-base', '--is-ancestor', deployment, base)
        changed = set(git(root, 'diff', '--name-only', parent, deployment, '--').splitlines())
        allowed = {'deploy/' + name + '/' + kind + '-amd64.json'
                   for name in VERIFY.OBSERVE.SERVICES for kind in ('image', 'release')}
        require(changed and changed <= allowed, 'Only AMD64 image/receipt reference commits can be reverted')
        services = sorted({path.split('/')[1] for path in changed})
        require(changed == {'deploy/' + name + '/' + kind + '-amd64.json'
                            for name in services for kind in ('image', 'release')},
                'Image values and receipts must change together')
        # A newer reference update must be handled explicitly, never silently
        # overwritten by reverting an older release on top of it.
        require(not git(root, 'diff', deployment, base, '--', *sorted(changed)),
                'Selected references changed after the deployment; refuse a stale rollback')
        old_images, released_images = images(root, parent), images(root, deployment)
        require(any(old_images[name]['reference'] != released_images[name]['reference'] for name in services),
                'No actual image reference change to roll back')
        clone = root / '.cache/helmsman-rollbacks' / uuid.uuid4().hex
        clone.parent.mkdir(parents=True, exist_ok=True)
        result.update(preparedClone=str(clone), baselineGitSha=parent, services=services,
                      restoredPaths=sorted(changed))
        git(root, 'clone', '--no-local', '--no-checkout', '--', str(root), str(clone))
        git(clone, 'remote', 'remove', 'origin')
        git(clone, 'checkout', '-b', 'codex/rollback-' + clone.name[:12], base)
        git(clone, 'revert', '--no-edit', deployment)
        rollback = git(clone, 'rev-parse', 'HEAD')
        require(git(clone, 'rev-parse', 'HEAD^') == base, 'Revert must be one new commit on the selected base')
        require(set(git(clone, 'diff', '--name-only', base, rollback).splitlines()) == changed,
                'Revert changed paths outside the reference commit')
        require(not git(clone, 'diff', parent, rollback, '--', *sorted(changed)), 'Revert did not restore exact baseline bytes')
        require(not git(clone, 'status', '--porcelain') and not git(clone, 'remote'), 'Prepared clone must be clean with no remotes')
        restored = images(clone, rollback)
        require(all(restored[name] == old_images[name] for name in services), 'Restored identities differ from baseline')
        result.update(status='passed', rollbackGitSha=rollback, restoredImages=restored,
                      releasedImages=released_images)
    except Exception as error:
        result['error'] = VERIFY.OBSERVE.safe_text(error)
    finally:
        result['completedAt'] = now()
        (output / 'commands.json').write_text(json.dumps(commands, indent=2) + '\n')
        (output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    require(result['status'] == 'passed', result.get('error', 'Rollback preparation failed'))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deployment-commit', required=True)
    parser.add_argument('--base-revision', required=True, help='Exact Git SHA onto which to prepare the revert')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = prepare(ROOT, args.deployment_commit, args.base_revision, args.output)
    print('PASS: unpushed isolated Git revert ' + result['rollbackGitSha'] + '; runtime rollback not tested')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        print('FAIL: ' + VERIFY.OBSERVE.safe_text(error), file=sys.stderr)
        sys.exit(1)
