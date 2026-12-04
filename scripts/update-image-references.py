#!/usr/bin/env python3
"""Commit verified immutable image references using optimistic Git concurrency.

Only an isolated, owned clone is reset. A rejected push is retried only after
main has advanced by a fast-forward; authentication/policy failures fail closed.
Git authentication uses child-process environment configuration, never a stored
credential or command argument. See git-config's GIT_CONFIG_COUNT and git-push's
NOTE ABOUT FAST-FORWARDS in the official Git documentation.
"""
import argparse
import base64
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ('gateway', 'auth', 'users', 'orders', 'inventory', 'notifications')
GITHUB_REMOTE = 'https://github.com/amovingman/Helmsman.git'
STATE = ROOT / '.cache/helmsman-references'
SPEC = importlib.util.spec_from_file_location('reference_release_verifier', ROOT / 'scripts/verify-release-images.py')
VERIFY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFY)


class UpdateError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise UpdateError(message)


def now():
    return datetime.now(timezone.utc).isoformat()


def serialize(value):
    return json.dumps(value, sort_keys=True, indent=2) + '\n'


def selected_services(value=None):
    if isinstance(value, str):
        value = value.split(',')
    value = list(SERVICES if value is None else value)
    require(value and len(value) == len(set(value)) and set(value) <= set(SERVICES),
            'Select distinct services from the six-service allowlist')
    return [service for service in SERVICES if service in value]


def validate_proof(release_path, verification_path):
    """Validate the entire release, even when updating a single service."""
    try:
        raw = Path(release_path).read_bytes()
        release = VERIFY.validate_manifest(json.loads(raw), pull=True)
        proof = json.loads(Path(verification_path).read_bytes())
    except (OSError, ValueError, VERIFY.VerificationError) as error:
        raise UpdateError('Cannot validate release and pull proof (' + type(error).__name__ + ')') from None
    digest = hashlib.sha256(raw).hexdigest()
    require(isinstance(proof, dict) and proof.get('status') == 'passed' and proof.get('pull') is True,
            'A successful fresh-pull verification is required')
    require(proof.get('manifestSha256') == digest, 'Pull proof does not bind these exact release manifest bytes')
    for key in ('source', 'platform', 'repositoryPrefix', 'tag'):
        require(proof.get(key) == release[key], 'Pull proof differs from publication: ' + key)
    source = release['source']
    require(release.get('buildInputs') == {'revision': source['gitSha'], 'fingerprint': source['fingerprint'], 'files': source['files']},
            'Publication build inputs differ from its source revision/fingerprint')
    require(source.get('dirty') is False, 'Publication must come from a clean source revision')
    verified = proof.get('verifiedImages')
    require(isinstance(verified, list) and len(verified) == 6 and all(isinstance(item, dict) for item in verified),
            'Pull proof must verify all six images')
    require({item.get('service') for item in verified} == set(SERVICES), 'Pull proof must contain the six distinct services')
    records = {item['service']: item for item in verified}
    for image in release['images']:
        actual = records[image['service']]
        require(actual.get('reference') == image['reference'] and actual.get('repositoryDigest') == image['reference'] and
                actual.get('configDigest') == image['configDigest'], 'Pull proof image identity differs from publication: ' + image['service'])
    require(isinstance(proof.get('initiallyAbsentReferences'), list) and
            sorted(proof['initiallyAbsentReferences']) == sorted(image['reference'] for image in release['images']),
            'Pull proof must establish absence of all six immutable references')
    return release, digest


def git_environment(mode, remote, environment=None):
    """Return a private Git environment; never serialize or print this value."""
    source = dict(os.environ if environment is None else environment)
    env = {key: value for key, value in source.items()
           if not key.startswith('GIT_') and key not in {'GH_WRITE_TOKEN', 'GH_WRITE_USERNAME', 'GH_TOKEN', 'GITHUB_TOKEN'}}
    entries = [('credential.helper', ''), ('commit.gpgsign', 'false'),
               ('init.templateDir', ''), ('protocol.ext.allow', 'never'), ('http.followRedirects', 'false')]
    if mode == 'github':
        require(remote == GITHUB_REMOTE, 'GitHub writes require the exact Helmsman HTTPS origin')
        require(source.get('GITHUB_ACTIONS') == 'true' and source.get('GITHUB_REPOSITORY') == 'amovingman/Helmsman' and
                source.get('GITHUB_REF') == 'refs/heads/main' and source.get('GITHUB_EVENT_NAME') in {'push', 'workflow_dispatch'},
                'GitHub writes require a trusted main-branch workflow context')
        token, username = source.get('GH_WRITE_TOKEN', ''), source.get('GH_WRITE_USERNAME', '')
        require(token and not any(character.isspace() for character in token) and
                re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,99}', username) is not None,
                'A temporary workflow write token and username are required')
        encoded = base64.b64encode((username + ':' + token).encode()).decode()
        entries.append(('http.' + GITHUB_REMOTE + '.extraheader', 'AUTHORIZATION: basic ' + encoded))
    else:
        require(mode == 'fixture', 'Unsupported updater mode')
    env.update(GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null',
               GIT_CONFIG_COUNT=str(len(entries)), GIT_AUTHOR_NAME='github-actions[bot]',
               GIT_AUTHOR_EMAIL='41898282+github-actions[bot]@users.noreply.github.com',
               GIT_COMMITTER_NAME='github-actions[bot]', GIT_COMMITTER_EMAIL='41898282+github-actions[bot]@users.noreply.github.com')
    for index, (key, value) in enumerate(entries):
        env['GIT_CONFIG_KEY_' + str(index)] = key
        env['GIT_CONFIG_VALUE_' + str(index)] = value
    return env


def validate_remote(remote, mode):
    require(isinstance(remote, str) and remote and not any(character in remote for character in '\r\n\x00'), 'Invalid remote URL')
    if mode == 'github':
        require(remote == GITHUB_REMOTE, 'GitHub writes require the exact Helmsman HTTPS origin')
        return remote
    require(mode == 'fixture', 'Unsupported updater mode')
    parsed = urlsplit(remote)
    if parsed.scheme == 'http':
        require(re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}/helmsman\.git', remote) is not None,
                'Fixture HTTP origin must be the owned loopback GitOps fixture')
        try:
            state = json.loads((ROOT / '.cache/helmsman-gitops/fixture.json').read_bytes())
            owner = json.loads((ROOT / '.cache/helmsman-local/owner.json').read_bytes())
        except (OSError, ValueError):
            raise UpdateError('Owned loopback GitOps fixture state is missing') from None
        require(state.get('hostRepoURL') == remote and state.get('fixtureId') and
                all(state.get(left) and state[left] == owner.get(right) for left, right in
                    [('ownerRunId', 'runId'), ('engineId', 'engineId'), ('nodeId', 'nodeId')]),
                'Loopback Git fixture does not match local ownership')
        return remote
    require(parsed.scheme in {'', 'file'} and not parsed.netloc and not parsed.query and not parsed.fragment,
            'Fixture origin must be a local bare repository under project .cache')
    candidate = Path(unquote(parsed.path))
    require(candidate.is_absolute(), 'Fixture origin must use an absolute local path')
    candidate = candidate.resolve()
    require(candidate.is_relative_to((ROOT / '.cache').resolve()) and candidate != (ROOT / '.cache').resolve() and candidate.is_dir(),
            'Fixture bare repository must be under project .cache')
    return str(candidate)


class Git:
    def __init__(self, env):
        self.env = env

    def run(self, repo, *args, check=True):
        command = ['git'] + (['-C', str(repo)] if repo else []) + list(args)
        try:
            result = subprocess.run(command, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            raise UpdateError('Git operation could not complete: ' + args[0]) from None
        if check and result.returncode:
            # Server messages may contain arbitrary data or reflected credentials.
            raise UpdateError('Git operation failed: ' + args[0] + ' (exit ' + str(result.returncode) + ')')
        return result

    def text(self, repo, *args):
        return self.run(repo, *args).stdout.strip()

    def ancestor(self, repo, older, newer):
        result = self.run(repo, 'merge-base', '--is-ancestor', older, newer, check=False)
        require(result.returncode in (0, 1), 'Cannot establish source revision ancestry')
        return result.returncode == 0

    def blob(self, repo, revision, name):
        result = subprocess.run(['git', '-C', str(repo), 'show', revision + ':' + name], env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        require(result.returncode == 0, 'Cannot read a production input at the published source revision')
        return result.stdout


def build_inputs(repo):
    """Match local-cluster.build_inputs without mutable module-global ROOT."""
    repo = Path(repo)
    paths = [repo / 'go.mod', repo / '.dockerignore', repo / 'containers/base-images.json']
    if (repo / 'go.sum').exists():
        paths.append(repo / 'go.sum')
    paths.extend(repo / 'services' / service / 'Dockerfile' for service in SERVICES)
    for folder in (repo / 'internal', repo / 'services'):
        paths.extend(path for path in folder.rglob('*.go') if not path.name.endswith('_test.go'))
    for path in paths:
        require(path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(repo.resolve()),
                'Production build input must be a regular file inside the clone')
    files = {path.relative_to(repo).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(paths)}
    return {'files': files, 'fingerprint': hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()}


def safe_file(repo, relative):
    path = repo / relative
    require(not any(parent.is_symlink() for parent in (path, *path.parents) if parent != repo.parent),
            'Deployment reference path must not contain a symlink')
    require(not path.exists() or path.is_file(), 'Deployment reference must be a regular file')
    return path


def read_json(path):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        raise UpdateError('Invalid existing deployment reference: ' + path.name) from None


def prepare_updates(repo, release, manifest_sha256, services, git):
    """Apply semantic changes only. Preserve the first successful receipt."""
    architecture = release['platform'].split('/')[1]
    images = {image['service']: image for image in release['images']}
    changed, values = [], {}
    semantic = ('schemaVersion', 'service', 'platform', 'sourceGitSha', 'sourceFingerprint', 'configDigest', 'reference')
    for service in services:
        image = images[service]
        image_name = 'deploy/' + service + '/image-' + architecture + '.json'
        receipt_name = 'deploy/' + service + '/release-' + architecture + '.json'
        image_path, receipt_path = safe_file(repo, image_name), safe_file(repo, receipt_name)
        value = {'image': {'repository': release['repositoryPrefix'] + '-' + service, 'tag': '', 'digest': image['digest']}}
        receipt = {'schemaVersion': 1, 'service': service, 'platform': release['platform'],
                   'sourceGitSha': release['source']['gitSha'], 'sourceFingerprint': release['source']['fingerprint'],
                   'configDigest': image['configDigest'], 'reference': image['reference'],
                   'verificationManifestSha256': manifest_sha256}
        run_id = os.environ.get('GITHUB_RUN_ID')
        if run_id:
            require(re.fullmatch(r'[0-9]{1,30}', run_id) is not None, 'Invalid publication workflow run ID')
            receipt['publicationRunId'] = run_id
        old_image = read_json(image_path) if image_path.exists() else None
        old_receipt = read_json(receipt_path) if receipt_path.exists() else None
        require((old_image is None) == (old_receipt is None), 'Image values and release receipt must exist together: ' + service)
        if old_receipt is not None:
            require(isinstance(old_receipt, dict) and type(old_receipt.get('schemaVersion')) is int and
                    old_receipt.get('schemaVersion') == 1 and old_receipt.get('service') == service and
                    old_receipt.get('platform') == release['platform'] and
                    re.fullmatch(r'[a-f0-9]{40}', str(old_receipt.get('sourceGitSha', ''))) is not None,
                    'Existing release receipt is invalid: ' + service)
            previous = old_receipt['sourceGitSha']
            current = receipt['sourceGitSha']
            if previous == current:
                require(all(old_receipt.get(key) == receipt[key] for key in semantic) and old_image == value,
                        'The same source revision cannot acquire different image content: ' + service)
                values[service] = {'path': image_name, 'image': old_image['image'], 'receipt': old_receipt}
                continue
            require(git.ancestor(repo, previous, current), 'Stale or incomparable source release: ' + service)
        image_path.parent.mkdir(parents=True, exist_ok=True)
        for path, relative, document in ((image_path, image_name, value), (receipt_path, receipt_name, receipt)):
            content = serialize(document).encode()
            if not path.exists() or path.read_bytes() != content:
                path.write_bytes(content)
                changed.append(relative)
        values[service] = {'path': image_name, 'image': value['image'], 'receipt': receipt}
    return sorted(changed), values


def assert_owned(repo, marker, identity, git):
    require(marker.is_file() and read_json(marker) == {'owner': identity, 'repo': str(repo)}, 'Updater clone ownership changed')
    require(repo.parent == STATE.resolve() and repo.name == 'work-' + identity and not repo.is_symlink(), 'Refuse to reset an unowned checkout')
    require(git.text(repo, 'rev-parse', '--show-toplevel') == str(repo) and
            git.text(repo, 'rev-parse', '--absolute-git-dir') == str(repo / '.git'), 'Updater must own an independent clone')


def fresh_output(output):
    path = Path(output).absolute()
    require(not path.exists() and not path.is_symlink(), 'Use a fresh output directory')
    resolved = path.resolve()
    allowed = (ROOT / '.cache', ROOT / 'docs/evidence')
    require(any(resolved.is_relative_to(parent.resolve()) and resolved != parent.resolve() for parent in allowed),
            'Output must be a fresh project .cache or docs/evidence directory')
    require(not any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(ROOT)), 'Output parents must not be symlinks')
    path.mkdir(parents=True)
    return path


def run_update(release_path, verification_path, *, services=None, output, remote, mode='fixture', branch='main', on_prepared=None, max_attempts=5):
    """Update selected references; callback(attempt, owned_repo, base_sha) aids tests."""
    output = fresh_output(output)
    report = {'schemaVersion': 1, 'status': 'failed', 'startedAt': now(), 'attempts': []}
    try:
        services = selected_services(services)
        require(branch == 'main', 'Only the main deployment branch is supported')
        require(type(max_attempts) is int and 1 <= max_attempts <= 5, 'Retry limit must be between one and five')
        release, manifest_sha256 = validate_proof(release_path, verification_path)
        remote = validate_remote(remote, mode)
        require(mode != 'github' or release['repositoryPrefix'] == 'ghcr.io/amovingman/helmsman',
                'GitHub updates require published GHCR images')
        git = Git(git_environment(mode, remote))
        if mode == 'fixture' and not remote.startswith('http://'):
            require(git.text(None, '--git-dir', remote, 'rev-parse', '--is-bare-repository') == 'true', 'Fixture origin must be bare')
        require(STATE.resolve() == STATE.absolute(), 'Updater state directory must not contain symlinks')
        STATE.mkdir(parents=True, exist_ok=True)
        identity = uuid.uuid4().hex
        repo, marker = STATE.resolve() / ('work-' + identity), STATE.resolve() / ('owner-' + identity + '.json')
        marker.write_text(serialize({'owner': identity, 'repo': str(repo)}))
        report.update(mode=mode, services=services, platform=release['platform'],
                      sourceGitSha=release['source']['gitSha'], sourceFingerprint=release['source']['fingerprint'],
                      verificationManifestSha256=manifest_sha256, workClone=str(repo))
        git.run(None, 'clone', '--no-local', '--single-branch', '--branch', branch, '--', remote, str(repo))
        for attempt in range(1, max_attempts + 1):
            assert_owned(repo, marker, identity, git)
            git.run(repo, 'fetch', '--no-tags', 'origin', 'refs/heads/main:refs/remotes/origin/main')
            base = git.text(repo, 'rev-parse', 'refs/remotes/origin/main')
            git.run(repo, 'reset', '--hard', base)
            require(not git.text(repo, 'status', '--porcelain'), 'Updater clone contains unexpected work')
            source = release['source']['gitSha']
            require(git.ancestor(repo, source, base), 'Published source must be an ancestor of current main')
            inputs = build_inputs(repo)
            require(inputs['fingerprint'] == release['source']['fingerprint'] and inputs['files'] == release['source']['files'],
                    'Published production build inputs are stale relative to current main')
            # Also bind the declared revision, not merely a later matching tree.
            source_files = {}
            for name in release['source']['files']:
                content = git.blob(repo, source, name)
                source_files[name] = hashlib.sha256(content).hexdigest()
            require(source_files == release['source']['files'], 'Published files do not match the source Git revision')
            changed, values = prepare_updates(repo, release, manifest_sha256, services, git)
            record = {'attempt': attempt, 'baseGitSha': base, 'changedPaths': changed}
            report['attempts'].append(record)
            report.update(values=values, changedPaths=changed)
            if not changed:
                record['pushResult'] = 'noop'
                report.update(status='noop', finalGitSha=base, completedAt=now())
                break
            allowed = {item for service in services for item in
                       ('deploy/' + service + '/image-' + release['platform'].split('/')[1] + '.json',
                        'deploy/' + service + '/release-' + release['platform'].split('/')[1] + '.json')}
            require(set(changed) <= allowed, 'Deployment changes escaped the service allowlist')
            require(not git.text(repo, 'diff', '--cached', '--name-only'), 'Refuse unrelated staged changes')
            git.run(repo, 'add', '--', *changed)
            staged = git.text(repo, 'diff', '--cached', '--name-only').splitlines()
            require(set(staged) == set(changed), 'Staged changes differ from the deployment allowlist')
            git.run(repo, 'commit', '-m', 'chore(deploy): update ' + ','.join(services) + ' ' + release['platform'].split('/')[1] + ' images')
            commit = git.text(repo, 'rev-parse', 'HEAD')
            record['commitGitSha'] = commit
            if on_prepared:
                on_prepared(attempt, repo, base)
            require(not git.text(repo, 'status', '--porcelain') and git.text(repo, 'rev-parse', 'HEAD') == commit,
                    'Prepared updater clone changed before push')
            require(set(git.text(repo, 'diff', '--name-only', base, commit).splitlines()) == set(changed),
                    'Prepared commit includes unrelated changes')
            pushed = git.run(repo, 'push', '--porcelain', 'origin', 'HEAD:refs/heads/main', check=False)
            if pushed.returncode == 0:
                record['pushResult'] = 'passed'
                report.update(status='passed', finalGitSha=commit, completedAt=now())
                break
            record['pushResult'] = 'rejected'
            record['pushExitCode'] = pushed.returncode
            # No server text is persisted: a server can reflect secrets.
            details = pushed.stdout + '\n' + pushed.stderr
            concurrent_rejection = (re.search(r'\[rejected\].*\((fetch first|non-fast-forward)\)', details) or
                                    re.search(r'cannot lock ref[^\n]+is at[^\n]+expected', details))
            require(bool(concurrent_rejection), 'Push rejected by policy, authentication, or an unclassified server error')
            git.run(repo, 'fetch', '--no-tags', 'origin', 'refs/heads/main:refs/remotes/origin/main')
            observed = git.text(repo, 'rev-parse', 'refs/remotes/origin/main')
            record['observedRemoteGitSha'] = observed
            require(observed != base, 'Push rejected without a concurrent main update; check branch rules or write permissions')
            require(git.ancestor(repo, base, observed), 'Remote main did not advance by a fast-forward')
            require(attempt < max_attempts, 'Concurrent update retry limit reached')
        require(report['status'] in {'passed', 'noop'}, 'Reference update did not complete')
    except Exception as error:
        # Keep failure evidence and the owned clone. Avoid unsafe exception data.
        message = str(error) if isinstance(error, UpdateError) else 'Reference update failed (' + type(error).__name__ + ')'
        report.update(error=message, completedAt=now())
        (output / 'result.json').write_text(serialize(report))
        if isinstance(error, UpdateError):
            raise
        raise UpdateError(message) from None
    (output / 'result.json').write_text(serialize(report))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--release', type=Path, required=True)
    parser.add_argument('--verification', type=Path, required=True)
    parser.add_argument('--services', default=','.join(SERVICES))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--remote', required=True)
    parser.add_argument('--mode', choices=('github', 'fixture'), required=True)
    parser.add_argument('--branch', default='main')
    args = parser.parse_args()
    try:
        result = run_update(args.release, args.verification, services=args.services, output=args.output,
                            remote=args.remote, mode=args.mode, branch=args.branch)
    except UpdateError as error:
        print('FAIL: ' + str(error), file=sys.stderr)
        return 1
    print('PASS: deployment references ' + result['status'] + '; ' + str(args.output / 'result.json'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
