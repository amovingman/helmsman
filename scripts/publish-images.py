#!/usr/bin/env python3
"""Build once, test, promote the tested archive, then verify digest-only pulls.

GHCR credentials are temporary job tokens on stdin, never evidence or Git.
https://docs.github.com/en/actions/tutorials/publish-packages/publish-docker-images
https://docs.docker.com/reference/cli/docker/buildx/imagetools/inspect/
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / '.cache/helmsman-publication'
SERVICES = ('gateway', 'auth', 'users', 'orders', 'inventory', 'notifications')
SOURCE_URL = 'https://github.com/amovingman/Helmsman'
GHCR_PREFIX = 'ghcr.io/amovingman/helmsman'
SHA = re.compile(r'sha256:[a-f0-9]{64}')


def module(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / file)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


LOCAL = module('publication_local', 'local-cluster.py')
VERIFY = module('publication_verify', 'verify-release-images.py')


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def now():
    return datetime.now(timezone.utc).isoformat()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n')


def file_hash(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            result.update(chunk)
    return result.hexdigest()


def fresh(path):
    require(not path.exists(), 'Use a fresh output directory: ' + str(path))
    path.mkdir(parents=True)


@contextmanager
def operation_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / '.operation.lock').open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another image publication operation is running') from None
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def run(command, *, log=None, timeout=180, private=False, data=None, allow_failure=False):
    try:
        result = subprocess.run(command, cwd=ROOT, text=True, input=data, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        def text(value):
            return value.decode(errors='replace') if isinstance(value, bytes) else value or ''
        result = subprocess.CompletedProcess(command, 124, text(error.stdout), text(error.stderr) + '\nCommand timed out\n')
    output = result.stdout + result.stderr
    for name in ('GHCR_TOKEN', 'GITHUB_TOKEN', 'DEMO_PASSWORD', 'AUTH_SIGNING_KEY'):
        if os.environ.get(name):
            output = output.replace(os.environ[name], '[REDACTED]')
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text('Private command output omitted\n' if private else output)
    if not allow_failure:
        require(result.returncode == 0, command[0] + ' ' + command[1] + ' failed' + ('; see ' + str(log) if log else '' if private else ': ' + output[-1200:]))
    return result


def native_platform():
    require(os.environ.get('DOCKER_HOST', '').startswith('unix://'), 'Select an explicit local Unix DOCKER_HOST; no context changes are made')
    require(not os.environ.get('DOCKER_CONTEXT'), 'Unset DOCKER_CONTEXT so the explicit socket selects the engine')
    value = run(['docker', 'info', '--format', '{{.Architecture}}']).stdout.strip()
    architecture = {'arm64': 'arm64', 'aarch64': 'arm64', 'amd64': 'amd64', 'x86_64': 'amd64'}.get(value)
    require(architecture is not None, 'Unsupported native Docker architecture')
    return 'linux/' + architecture


def configuration_digest(inspection):
    value = inspection.get('Descriptor', {}).get('annotations', {}).get('config.digest', inspection['Id'])
    require(SHA.fullmatch(value), 'Invalid configuration digest')
    return value


def inspect_image(reference):
    actual = json.loads(run(['docker', 'image', 'inspect', reference]).stdout)[0]
    digest = VERIFY.resolve_configuration_digest(actual, reference, 'linux/' + actual['Architecture'], run)
    actual['Descriptor'] = dict(actual.get('Descriptor') or {})
    actual['Descriptor']['annotations'] = dict(actual['Descriptor'].get('annotations') or {})
    actual['Descriptor']['annotations']['config.digest'] = digest
    return actual


def check_image(inspection, image, manifest):
    architecture = manifest['platform'].split('/')[1]
    labels = inspection.get('Config', {}).get('Labels', {}) or {}
    require(inspection['Os'] == 'linux' and inspection['Architecture'] == architecture, 'Image platform differs from tested candidate')
    require(configuration_digest(inspection) == image['configDigest'], 'Image configuration differs from tested candidate')
    require(inspection['Config'].get('User') == '65532:65532', 'Image is not the required non-root runtime')
    require(labels.get('org.opencontainers.image.source') == SOURCE_URL and
            labels.get('org.opencontainers.image.revision') == manifest['source']['gitSha'] and
            labels.get('io.helmsman.publication.inputs') == manifest['source']['fingerprint'], 'Image source metadata differs')


def verification_sources():
    paths = ('scripts/publish-images.py', 'scripts/verify-release-images.py', 'scripts/registry-fixture.py', 'scripts/test-containers.py', 'scripts/smoke-six-flow.py', 'scripts/smoke-read-flow.py', 'scripts/local-cluster.py', '.github/workflow-examples/images.yml', 'containers/registry-image.json')
    return {name: file_hash(ROOT / name) for name in paths}


def build(output, platform):
    drivers = verification_sources()
    require(platform == native_platform(), 'Build images natively for the selected platform')
    inputs = LOCAL.build_inputs()
    epoch = run(['git', 'show', '-s', '--format=%ct', inputs['revision']]).stdout.strip()
    require(re.fullmatch('[0-9]+', epoch), 'Missing reproducible source timestamp')
    run_id = uuid.uuid4().hex
    manifest = {'schemaVersion': 1, 'status': 'built', 'builtAt': now(), 'runId': run_id,
                'source': {'gitSha': inputs['revision'], 'fingerprint': inputs['fingerprint'], 'files': inputs['files'],
                           'dirty': bool(run(['git', 'status', '--porcelain']).stdout.strip())},
                'buildInputs': inputs, 'verificationSources': drivers, 'sourceDateEpoch': int(epoch), 'platform': platform, 'repositoryPrefix': GHCR_PREFIX,
                'tag': 'sha-' + inputs['revision'] + '-' + platform.split('/')[1], 'images': []}
    for service in SERVICES:
        LOCAL.assert_build_inputs(inputs)
        reference = 'helmsman-publication/' + run_id + '/' + service + ':candidate'
        run(['docker', 'buildx', 'build', '--platform', platform, '--load', '--provenance=false', '--sbom=false', '--progress', 'plain',
             '--file', 'services/' + service + '/Dockerfile', '--tag', reference, '--build-arg', 'SOURCE_DATE_EPOCH=' + epoch,
             '--label', 'org.opencontainers.image.source=' + SOURCE_URL, '--label', 'org.opencontainers.image.revision=' + inputs['revision'],
             '--label', 'io.helmsman.publication.inputs=' + inputs['fingerprint'], '.'], log=output / ('build-' + service + '.txt'), timeout=900)
        inspection = inspect_image(reference)
        image = {'service': service, 'localReference': reference, 'configDigest': configuration_digest(inspection), 'buildImageId': inspection['Id']}
        check_image(inspection, image, manifest)
        manifest['images'].append(image)
        LOCAL.assert_build_inputs(inputs)
    candidate = output / 'candidate.json'
    write(candidate, manifest)
    run(['python3', 'scripts/verify-release-images.py', '--manifest', str(candidate), '--output', str(output / 'pretest')],
        log=output / 'pretest-console.txt', timeout=600)
    pretest = json.loads((output / 'pretest/result.json').read_text())
    require(pretest['status'] == 'passed' and pretest['manifestSha256'] == file_hash(candidate), 'Candidate runtime validation did not pass for these bytes')
    archive = output / 'images.tar'
    run(['docker', 'image', 'save', '--output', str(archive), *[image['localReference'] for image in manifest['images']]], log=output / 'archive-save.txt', timeout=240)
    LOCAL.assert_build_inputs(inputs)
    proof = {'status': 'passed', 'validatedAt': now(), 'candidateSha256': file_hash(candidate), 'archiveSha256': file_hash(archive),
             'sourceGitSha': inputs['revision'], 'platform': platform,
             'configDigests': {image['service']: image['configDigest'] for image in manifest['images']},
             'pretestSha256': file_hash(output / 'pretest/result.json'), 'runtimeSha256': file_hash(output / 'pretest/runtime/result.json')}
    require(verification_sources() == drivers, 'Publishing driver changed during verification; rerun the checkpoint')
    write(output / 'proof.json', proof)
    return {'status': 'passed', 'sourceGitSha': inputs['revision'], 'platform': platform, 'services': list(SERVICES), 'archiveSha256': proof['archiveSha256']}


def validate_promotion(folder):
    for name in ('candidate.json', 'proof.json', 'images.tar', 'pretest/result.json', 'pretest/runtime/result.json'):
        path = folder / name
        require(path.is_file() and not path.is_symlink(), 'Missing or linked promotion input: ' + name)
    manifest = json.loads((folder / 'candidate.json').read_text())
    proof = json.loads((folder / 'proof.json').read_text())
    pretest = json.loads((folder / 'pretest/result.json').read_text())
    runtime = json.loads((folder / 'pretest/runtime/result.json').read_text())
    require(manifest.get('schemaVersion') == 1 and manifest.get('status') == 'built', 'Incomplete candidate manifest')
    require(proof.get('status') == pretest.get('status') == runtime.get('status') == 'passed', 'Failed tests block publication')
    require(proof.get('candidateSha256') == pretest.get('manifestSha256') == file_hash(folder / 'candidate.json'), 'Candidate changed after testing')
    require(proof.get('archiveSha256') == file_hash(folder / 'images.tar'), 'Tested image archive changed')
    require(proof.get('sourceGitSha') == manifest['source']['gitSha'] and re.fullmatch('[0-9a-f]{40}', manifest['source']['gitSha']), 'Invalid source Git revision')
    require(manifest['platform'] in ('linux/arm64', 'linux/amd64') and proof.get('platform') == manifest['platform'], 'Invalid promotion platform')
    require(manifest['tag'] == 'sha-' + manifest['source']['gitSha'] + '-' + manifest['platform'].split('/')[1], 'Tag must contain full Git SHA and architecture')
    images = manifest.get('images', [])
    require(len(images) == 6 and {image.get('service') for image in images} == set(SERVICES), 'Publication requires exactly six tested images')
    expected = {image['service']: image['configDigest'] for image in images}
    require(proof.get('configDigests') == expected and all(SHA.fullmatch(value) for value in expected.values()), 'Tested image identity set differs')
    require(re.fullmatch('[0-9a-f]{32}', manifest.get('runId', '')), 'Invalid candidate owner')
    for image in images:
        require(image['localReference'] == 'helmsman-publication/' + manifest['runId'] + '/' + image['service'] + ':candidate', 'Candidate image is outside its owned namespace')
    VERIFY.validate_manifest(manifest, False)
    require(manifest.get('buildInputs') == {'revision': manifest['source']['gitSha'], 'fingerprint': manifest['source']['fingerprint'], 'files': manifest['source']['files']}, 'Candidate build inputs differ from verified source')
    require(proof.get('pretestSha256') == file_hash(folder / 'pretest/result.json') and proof.get('runtimeSha256') == file_hash(folder / 'pretest/runtime/result.json'), 'Runtime evidence changed after testing')
    return manifest


def authorize_target(prefix, manifest):
    if prefix == GHCR_PREFIX:
        require(os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('GITHUB_REPOSITORY', '').lower() == 'amovingman/helmsman'
                and os.environ.get('GITHUB_REF') == 'refs/heads/main' and os.environ.get('GITHUB_EVENT_NAME') in ('push', 'workflow_dispatch'),
                'GHCR publication is restricted to trusted main workflows')
        require(os.environ.get('GITHUB_SHA') == manifest['source']['gitSha'] and manifest['source'].get('dirty') is False,
                'GHCR candidate must be the clean current workflow revision')
        return
    require(re.fullmatch(r'127\.0\.0\.1:[1-9][0-9]{0,4}/helmsman', prefix), 'Unsupported repository prefix')
    record = json.loads((STATE / 'registry.json').read_text())
    require(record.get('repositoryPrefix') == prefix and record.get('engineId') == LOCAL.engine_id(), 'Local registry target ownership differs')
    # The fixture status command independently verifies every recorded identity.
    run(['python3', 'scripts/registry-fixture.py', 'status'], private=True)


@contextmanager
def registry_auth(prefix):
    if prefix != GHCR_PREFIX:
        yield
        return
    token = os.environ.get('GHCR_TOKEN')
    username = os.environ.get('GHCR_USERNAME')
    require(bool(token) and bool(username), 'Use the job-scoped GHCR token and actor')
    previous = os.environ.get('DOCKER_CONFIG')
    STATE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='auth-', dir=STATE) as temporary:
        path = Path(temporary)
        path.chmod(0o700)
        if previous and (Path(previous) / 'cli-plugins').is_dir():
            (path / 'cli-plugins').symlink_to((Path(previous) / 'cli-plugins').resolve(), target_is_directory=True)
        os.environ['DOCKER_CONFIG'] = str(path)
        try:
            run(['docker', 'login', 'ghcr.io', '--username', username, '--password-stdin'], data=token + '\n', private=True)
            yield
        finally:
            if previous is None:
                os.environ.pop('DOCKER_CONFIG', None)
            else:
                os.environ['DOCKER_CONFIG'] = previous


def remote_manifest(reference, output=None, missing_ok=False):
    result = run(['docker', 'buildx', 'imagetools', 'inspect', '--format', '{{json .Manifest}}', reference], allow_failure=True, timeout=90)
    if result.returncode:
        # Refuse auth/network/registry failures rather than treating them as absence.
        if missing_ok and re.search(r'(manifest unknown|not found|404 Not Found)', result.stderr, re.I) and not re.search(r'(unauthorized|denied|forbidden)', result.stderr, re.I):
            return None
        raise RuntimeError('Remote image lookup failed: ' + reference + ': ' + VERIFY.safe_text(result.stderr[-600:]))
    descriptor = json.loads(result.stdout)
    require(SHA.fullmatch(descriptor.get('digest', '')), 'Registry returned no immutable manifest digest')
    raw = json.loads(run(['docker', 'buildx', 'imagetools', 'inspect', '--raw', reference + '@' + descriptor['digest'] if '@' not in reference else reference], timeout=90).stdout)
    require(raw.get('schemaVersion') == 2 and 'config' in raw and SHA.fullmatch(raw['config'].get('digest', '')), 'Expected one native single-platform registry manifest')
    if output:
        write(output, {'descriptor': descriptor, 'manifest': raw})
    return {'digest': descriptor['digest'], 'configDigest': raw['config']['digest']}


def package_metadata(service):
    token = os.environ.get('GHCR_TOKEN')
    require(bool(token), 'A scoped workflow token is required for package metadata')
    request = Request('https://api.github.com/users/amovingman/packages/container/helmsman-' + service,
                      headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2026-03-10'})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise RuntimeError('Package metadata request failed with HTTP ' + str(error.code)) from None


def validate_package_metadata(package, service):
    require(package.get('name') == 'helmsman-' + service and package.get('package_type') == 'container', 'Unexpected registry package identity')
    require(package.get('url') == 'https://api.github.com/users/amovingman/packages/container/helmsman-' + service, 'Registry package namespace differs')
    require(package.get('visibility') == 'private', 'Refusing publication into a non-private package')
    owner = package.get('owner')
    require(owner is None or isinstance(owner, dict) and isinstance(owner.get('login'), str) and owner['login'].lower() == 'amovingman', 'Registry package owner differs')
    # GitHub's package schema makes both owner and repository optional/nullable.
    # Bind the owner namespace through the required canonical package API URL.
    # Actual image source labels/config digests and fresh workflow pulls remain
    # independently mandatory; absent REST association is not a link claim.
    repository = package.get('repository')
    require(repository is None or isinstance(repository, dict), 'Invalid package repository metadata')
    reported = repository.get('full_name') if repository is not None else None
    require(repository is None or isinstance(reported, str) and reported.lower() == 'amovingman/helmsman', 'Registry package is associated with a different repository')
    name = (repository or {}).get('name')
    require(name is None or isinstance(name, str) and name.lower() == 'helmsman', 'Registry package is associated with a different repository')
    return {'name': package['name'], 'visibility': 'private', 'ownerNamespace': 'amovingman', 'url': package['url'],
            'repositoryAssociation': reported or 'not returned',
            'sourceRepository': SOURCE_URL, 'sourceVerification': 'required OCI labels and tested configuration digest'}


def check_package_scope(prefix, output, require_exists=False):
    if prefix != GHCR_PREFIX:
        return None
    observed = {}
    for service in SERVICES:
        package = package_metadata(service)
        if require_exists:
            for _ in range(5):
                if package is not None:
                    break
                time.sleep(2)
                package = package_metadata(service)
            require(package is not None, 'Published package metadata is unavailable: ' + service)
        if package is not None:
            # Preserve only safe metadata needed to explain an ownership refusal.
            projection = {key: package.get(key) for key in ('name', 'package_type', 'visibility', 'url')}
            projection['ownerLogin'] = (package.get('owner') or {}).get('login') if isinstance(package.get('owner'), dict) else None
            projection['repositoryFullName'] = (package.get('repository') or {}).get('full_name') if isinstance(package.get('repository'), dict) else None
            write(output.with_name(output.stem + '-observations.json'), dict(observed, **{service: projection}))
        observed[service] = validate_package_metadata(package, service) if package is not None else {'name': 'helmsman-' + service, 'state': 'not found; new packages default private'}
    write(output, observed)
    return observed


def publish(folder, output, prefix):
    # Every refusal above this boundary happens before login, load or push.
    manifest = validate_promotion(folder)
    LOCAL.assert_build_inputs(manifest['buildInputs'])
    require(manifest.get('verificationSources') == verification_sources(), 'Promotion verification source changed')
    require(manifest['platform'] == native_platform(), 'Promotion must run on the tested native architecture')
    authorize_target(prefix, manifest)
    check_package_scope(prefix, output / 'registry-scope-before.json')
    with registry_auth(prefix):
        run(['docker', 'image', 'load', '--input', str(folder / 'images.tar')], log=output / 'archive-load.txt', timeout=240)
        for image in manifest['images']:
            check_image(inspect_image(image['localReference']), image, manifest)
        # Validate every existing tag before any push, avoiding a partial overwrite.
        prior = {}
        for image in manifest['images']:
            tag = prefix + '-' + image['service'] + ':' + manifest['tag']
            remote = remote_manifest(tag, missing_ok=True)
            require(remote is None or remote['configDigest'] == image['configDigest'], 'Refusing to overwrite an existing source tag with different tested content')
            prior[image['service']] = remote
        release = dict(manifest, status='publishing', repositoryPrefix=prefix, publicationStartedAt=now(), images=[])
        write(output / 'release.json', release)
        for image in manifest['images']:
            tag = prefix + '-' + image['service'] + ':' + manifest['tag']
            if prior[image['service']] is None:
                run(['docker', 'tag', image['localReference'], tag])
                run(['docker', 'push', tag], log=output / ('push-' + image['service'] + '.txt'), timeout=300)
            remote = remote_manifest(tag, output / ('remote-' + image['service'] + '.json'))
            require(remote['configDigest'] == image['configDigest'], 'Published configuration differs from the tested image')
            release['images'].append(dict(image, repository=prefix + '-' + image['service'], tagReference=tag, digest=remote['digest'],
                                          reference=prefix + '-' + image['service'] + '@' + remote['digest'], reused=prior[image['service']] is not None))
            write(output / 'release.json', release)
        release['packageScope'] = check_package_scope(prefix, output / 'registry-scope-after.json', require_exists=True)
        release.update(status='published', publishedAt=now())
        write(output / 'release.json', release)
    return {'status': 'passed', 'sourceGitSha': manifest['source']['gitSha'], 'services': list(SERVICES), 'repositoryPrefix': prefix}


def pull_test(manifest_file, output):
    manifest = json.loads(manifest_file.read_text())
    require(manifest.get('status') == 'published' and len(manifest.get('images', [])) == 6, 'Require a completed six-image release')
    prefix = manifest['repositoryPrefix']
    require(prefix == GHCR_PREFIX or re.fullmatch(r'127\.0\.0\.1:[1-9][0-9]{0,4}/helmsman', prefix), 'Unsupported pull repository')
    require(manifest['platform'] == native_platform(), 'Run pulled images natively')
    with registry_auth(prefix):
        run(['python3', 'scripts/verify-release-images.py', '--manifest', str(manifest_file), '--output', str(output / 'verification'), '--pull'],
            log=output / 'verification-console.txt', timeout=600)
    result = json.loads((output / 'verification/result.json').read_text())
    require(result['status'] == 'passed', 'Pulled release runtime checks failed')
    return {'status': 'passed', 'services': list(SERVICES), 'sourceGitSha': manifest['source']['gitSha'], 'platform': manifest['platform']}


def local_check(output, platform):
    require(platform == native_platform(), 'Run the local checkpoint natively')
    drivers = verification_sources()
    registry_started = False
    expected_fixture = uuid.uuid4().hex
    require(not (STATE / 'registry.json').exists(), 'Stop the existing registry fixture before a fresh local checkpoint')
    result = {'status': 'failed', 'startedAt': now()}
    try:
        run(['python3', 'scripts/registry-fixture.py', 'start', '--run-id', expected_fixture], log=output / 'registry-start.txt', timeout=900)
        registry_started = True
        record = json.loads((STATE / 'registry.json').read_text())
        folder = output / 'build'
        fresh(folder)
        build(folder, platform)
        # Exercise a real failed gate. No target tags may exist afterwards.
        proof = folder / 'proof.json'
        original = proof.read_text()
        changed = json.loads(original)
        changed['status'] = 'failed'
        write(proof, changed)
        try:
            try:
                publish(folder, output / 'negative', record['repositoryPrefix'])
            except RuntimeError as error:
                require('Failed tests block publication' in str(error), 'Negative trial failed for an unexpected reason')
            else:
                raise RuntimeError('A failed test gate allowed publication')
            tags = {}
            opener = build_opener(ProxyHandler({}))
            for service in SERVICES:
                url = 'http://' + record['hostRegistry'] + '/v2/helmsman-' + service + '/tags/list'
                try:
                    with opener.open(url, timeout=5) as response:
                        tags[service] = json.load(response).get('tags') or []
                except HTTPError as error:
                    require(error.code == 404, 'Negative gate registry observation failed')
                    tags[service] = []
            require(all(not value for value in tags.values()), 'The failed gate published a tag')
            write(output / 'failure-blocked.json', {'status': 'passed', 'failedProofRefused': True, 'registryTagsAfterRefusal': tags})
        finally:
            proof.write_text(original)
        published = output / 'published'
        fresh(published)
        publish(folder, published, record['repositoryPrefix'])
        release = json.loads((published / 'release.json').read_text())
        replay = output / 'replayed'
        fresh(replay)
        publish(folder, replay, record['repositoryPrefix'])
        repeated = json.loads((replay / 'release.json').read_text())
        require(all(image['reused'] for image in repeated['images']) and
                [image['reference'] for image in repeated['images']] == [image['reference'] for image in release['images']],
                'A matching release replay did not reuse all immutable digests')
        for image in release['images']:
            # Remove only this fixture's aliases, preserving the tested candidate
            # and every unrelated image/tag. Shared layer cache may still exist.
            check_image(inspect_image(image['localReference']), image, release)
            check_image(inspect_image(image['tagReference']), image, release)
            run(['docker', 'image', 'rm', image['tagReference']], log=output / ('untag-' + image['service'] + '.txt'))
            remaining = run(['docker', 'image', 'inspect', image['reference']], allow_failure=True)
            if remaining.returncode == 0:
                check_image(json.loads(remaining.stdout)[0], image, release)
                run(['docker', 'image', 'rm', image['reference']], log=output / ('untag-digest-' + image['service'] + '.txt'))
            check_image(inspect_image(image['localReference']), image, release)
        pulled = output / 'pulled'
        fresh(pulled)
        pull_test(published / 'release.json', pulled)
        LOCAL.assert_build_inputs(json.loads((folder / 'candidate.json').read_text())['buildInputs'])
        require(verification_sources() == drivers, 'Publishing driver changed during verification; rerun the checkpoint')
        result.update(status='passed', platform=platform, services=list(SERVICES), scope='owned local registry round trip; shared layer cache may exist, fresh GHCR consumer job is separate')
    finally:
        record_path = STATE / 'registry.json'
        owned_record = record_path.exists() and json.loads(record_path.read_text()).get('fixtureRunId') == expected_fixture
        if registry_started or owned_record:
            require(owned_record, 'Registry identity changed; refusing cleanup')
            stopped = run(['python3', 'scripts/registry-fixture.py', 'stop'], log=output / 'registry-stop.txt', timeout=150, allow_failure=True)
            if stopped.returncode:
                result.update(status='failed', cleanupError='Owned registry cleanup failed')
        result['completedAt'] = now()
        write(output / 'local-result.json', result)
    require(result['status'] == 'passed', result.get('cleanupError', 'Local publishing gate failed'))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('build', 'local-check'):
        command = sub.add_parser(name)
        command.add_argument('--output', required=True, type=Path)
        command.add_argument('--platform', required=True, choices=['linux/arm64', 'linux/amd64'])
    command = sub.add_parser('publish')
    command.add_argument('--input', required=True, type=Path)
    command.add_argument('--output', required=True, type=Path)
    command.add_argument('--repository-prefix', required=True)
    command = sub.add_parser('pull-test')
    command.add_argument('--manifest', required=True, type=Path)
    command.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    os.environ['PATH'] = str(ROOT / '.tools/platform/bin') + os.pathsep + os.environ.get('PATH', '')
    fresh(args.output)
    result = {'status': 'failed', 'startedAt': now(), 'command': args.command}
    try:
        with operation_lock():
            if args.command == 'build':
                value = build(args.output, args.platform)
            elif args.command == 'publish':
                value = publish(args.input, args.output, args.repository_prefix)
            elif args.command == 'pull-test':
                value = pull_test(args.manifest, args.output)
            else:
                value = local_check(args.output, args.platform)
        result.update(value)
    except Exception as error:
        result['error'] = type(error).__name__ + ': ' + str(error)
    finally:
        result['completedAt'] = now()
        write(args.output / 'result.json', result)
    require(result['status'] == 'passed', result.get('error', 'Publication failed'))
    print('PASS: ' + args.command + ' six service images; ' + str(args.output / 'result.json'))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        print('FAIL: ' + str(error), file=sys.stderr)
        sys.exit(1)
