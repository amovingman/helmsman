#!/usr/bin/env python3
"""Verify six candidate or registry-digest images with existing runtime checks.

Published mode requires an absent digest reference before each pull. It proves
registry retrieval; a separate fresh consumer job provides layer-cache isolation.
The existing container harness checks lifecycle, runtime security, and both full
six-service scenarios. No registry credentials are accepted as CLI arguments.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ('gateway', 'auth', 'users', 'orders', 'inventory', 'notifications')
SOURCE_URL = 'https://github.com/amovingman/Helmsman'
LABELS = ('org.opencontainers.image.source', 'org.opencontainers.image.revision', 'io.helmsman.publication.inputs')
SHA = r'sha256:[a-f0-9]{64}'


class VerificationError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise VerificationError(message)


def now():
    return datetime.now(timezone.utc).isoformat()


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def validate_manifest(data, pull):
    require(isinstance(data, dict) and type(data.get('schemaVersion')) is int and data['schemaVersion'] == 1, 'Unsupported release manifest schema')
    require(data.get('status') == ('published' if pull else 'built'), 'Manifest status does not match candidate/published verification mode')
    source = data.get('source')
    require(isinstance(source, dict) and matches(r'[a-f0-9]{40}', source.get('gitSha')) and matches(r'[a-f0-9]{64}', source.get('fingerprint')), 'Source revision and fingerprint must be full SHA values')
    files = source.get('files')
    require(isinstance(files, dict) and files, 'Production source allowlist is missing')
    for name, digest in files.items():
        require(isinstance(name, str) and name == Path(name).as_posix() and '..' not in Path(name).parts and
                (name in {'go.mod', 'go.sum', '.dockerignore', 'containers/base-images.json'} or
                 matches(r'(internal|services)/[a-zA-Z0-9_./-]+\.go', name) and not name.endswith('_test.go') or
                 matches(r'services/(gateway|auth|users|orders|inventory|notifications)/Dockerfile', name)) and
                matches(r'[a-f0-9]{64}', digest), 'Invalid production source path or SHA')
    require(hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() == source['fingerprint'], 'Source file allowlist does not match its fingerprint')
    require(data.get('platform') in {'linux/arm64', 'linux/amd64'}, 'Unsupported release platform')
    prefix = data.get('repositoryPrefix')
    if prefix != 'ghcr.io/amovingman/helmsman':
        require(matches(r'127\.0\.0\.1:([0-9]{1,5})/helmsman', prefix), 'Registry must be the declared GHCR namespace or explicit loopback fixture')
        port = int(prefix.split(':', 1)[1].split('/', 1)[0])
        require(1 <= port <= 65535, 'Invalid loopback registry port')
    require(data.get('tag') == 'sha-' + source['gitSha'] + '-' + data['platform'].split('/')[1], 'Release tag must bind full source SHA and architecture')
    images = data.get('images')
    require(isinstance(images, list) and len(images) == 6 and all(isinstance(image, dict) for image in images), 'Expected exactly six image records')
    require({image.get('service') for image in images} == set(SERVICES), 'Expected exactly the six distinct services')
    for image in images:
        service = image['service']
        require(matches(r'helmsman-publication/[a-z0-9][a-z0-9-]{0,63}/' + service + r':candidate', image.get('localReference')), 'Invalid private candidate reference')
        require(matches(SHA, image.get('configDigest')), 'Invalid expected configuration digest')
        if image.get('repository') is not None:
            require(image['repository'] == prefix + '-' + service, 'Image repository differs from release namespace')
        if image.get('tagReference') is not None:
            require(image['tagReference'] == prefix + '-' + service + ':' + data['tag'], 'Image tag reference differs from release tag')
        if pull:
            require(matches(SHA, image.get('digest')) and image.get('reference') == prefix + '-' + service + '@' + image['digest'], 'Published images require the exact immutable repository digest')
    return data


def config_digest(actual):
    descriptor = actual.get('Descriptor')
    if descriptor is not None:
        require(isinstance(descriptor, dict), 'Invalid Docker image descriptor')
        value = (descriptor.get('annotations') or {}).get('config.digest')
        require(value is not None, 'Docker descriptor configuration identity must be resolved from saved content')
    else:
        # Classic Docker identifies images by the configuration digest.
        value = actual.get('Id')
    require(matches(SHA, value), 'Invalid Docker configuration identity')
    return value


def archive_file(stream, name, limit):
    require(isinstance(name, str) and name == Path(name).as_posix() and
            not Path(name).is_absolute() and '..' not in Path(name).parts and
            matches(r'[a-zA-Z0-9_./-]+', name), 'Unsafe saved-image metadata path')
    members = [member for member in stream.getmembers() if member.name == name]
    require(len(members) == 1 and members[0].isfile() and 0 < members[0].size <= limit,
            'Saved-image metadata must be one bounded regular file')
    return stream.extractfile(members[0]).read(limit + 1)


def resolve_configuration_digest(actual, reference, platform, executor):
    """Read the configuration identity without confusing a Docker 29 manifest ID.

    Docker 29 can omit the config.digest descriptor annotation after a pull or
    archive load. Save that one native image privately, hash its actual config
    bytes and bind the saved metadata to inspection. Nothing is extracted into
    the filesystem or included in evidence; the temporary archive is removed.
    """
    descriptor = actual.get('Descriptor')
    if descriptor is None or isinstance(descriptor, dict) and 'config.digest' in (descriptor.get('annotations') or {}):
        return config_digest(actual)
    require(isinstance(descriptor, dict), 'Invalid Docker image descriptor')
    require(platform in ('linux/arm64', 'linux/amd64') and actual.get('Os') == 'linux' and
            actual.get('Architecture') == platform.split('/')[1], 'Saved image must match the native release platform')
    require(matches(r'[a-z0-9][a-z0-9._:/@-]*', reference), 'Invalid saved-image reference')
    try:
        with tempfile.TemporaryDirectory(prefix='helmsman-image-config-') as temporary:
            archive = Path(temporary) / 'image.tar'
            completed = executor(['docker', 'image', 'save', '--output', str(archive), reference], timeout=240)
            require(completed.returncode == 0, 'Saving image configuration failed')
            with tarfile.open(archive, 'r:*') as stream:
                manifest = json.loads(archive_file(stream, 'manifest.json', 1 << 20))
                require(isinstance(manifest, list) and len(manifest) == 1 and isinstance(manifest[0], dict),
                        'Saved image must contain exactly one native manifest')
                raw = archive_file(stream, manifest[0].get('Config'), 16 << 20)
            saved = json.loads(raw)
            require(isinstance(saved, dict) and saved.get('os') == actual['Os'] and saved.get('architecture') == actual['Architecture'],
                    'Saved image platform differs from inspection')
            inspected_layers = actual.get('RootFS', {}).get('Layers')
            require(isinstance(inspected_layers, list) and inspected_layers and all(matches(SHA, layer) for layer in inspected_layers),
                    'Inspected image has no valid root filesystem identities')
            rootfs = saved.get('rootfs') or {}
            require(rootfs.get('type') == 'layers' and rootfs.get('diff_ids') == inspected_layers,
                    'Saved root filesystem differs from inspection')
            config, inspected_config = saved.get('config') or {}, actual.get('Config') or {}
            require(config.get('User') == inspected_config.get('User') and
                    (config.get('Labels') or {}) == (inspected_config.get('Labels') or {}),
                    'Saved runtime user or source labels differ from inspection')
            return 'sha256:' + hashlib.sha256(raw).hexdigest()
    except (OSError, tarfile.TarError, ValueError, KeyError, TypeError) as error:
        raise VerificationError('Saved image configuration could not be validated (' + type(error).__name__ + ')') from None


def validate_inspection(actual, data, image):
    require(isinstance(actual, dict) and matches(SHA, actual.get('Id')), 'Docker returned no immutable image identity')
    require(actual.get('Os') == 'linux' and actual.get('Architecture') == data['platform'].split('/')[1], 'Image platform differs from the release platform')
    require(config_digest(actual) == image['configDigest'], 'Image configuration differs from tested candidate')
    require(type(actual.get('Size')) is int and actual['Size'] > 0, 'Image has no reported byte size')
    config = actual.get('Config', {})
    require(config.get('User') == '65532:65532', 'Image is not configured for required non-root UID/GID')
    labels = config.get('Labels') or {}
    require(labels.get(LABELS[0]) == SOURCE_URL and labels.get(LABELS[1]) == data['source']['gitSha'] and labels.get(LABELS[2]) == data['source']['fingerprint'], 'Image source labels differ from the release source')
    layers = actual.get('RootFS', {}).get('Layers')
    require(isinstance(layers, list) and layers and all(matches(SHA, layer) for layer in layers), 'Image root filesystem has no valid layer identities')
    if data['status'] == 'published':
        require(image['reference'] in (actual.get('RepoDigests') or []), 'Pulled image does not carry the intended repository digest')
    return actual


def safe_inspection(actual, published_reference=None):
    """Export only fields used for identity verification; never image Env data."""
    safe = {key: actual.get(key) for key in ('Id', 'Os', 'Architecture', 'Size')}
    safe['RepoDigests'] = [published_reference] if published_reference else [value for value in actual.get('RepoDigests', []) if matches(r'[a-z0-9][a-z0-9._:/-]*@' + SHA, value)]
    safe['Config'] = {'User': actual.get('Config', {}).get('User'),
                      'Labels': {key: actual.get('Config', {}).get('Labels', {}).get(key) for key in LABELS}}
    safe['Descriptor'] = {'annotations': {'config.digest': config_digest(actual)}}
    safe['RootFS'] = {'Type': actual.get('RootFS', {}).get('Type'), 'Layers': actual.get('RootFS', {}).get('Layers')}
    return safe


def safe_text(value):
    value = value.decode(errors='replace') if isinstance(value, bytes) else str(value or '')
    for name, secret in os.environ.items():
        if secret and name.upper().endswith(('TOKEN', 'PASSWORD', 'SECRET', 'SIGNING_KEY')):
            value = value.replace(secret, '[REDACTED]')
    value = re.sub(r'v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', '[REDACTED_TOKEN]', value)
    return re.sub(r'(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]+', '[REDACTED_GITHUB_TOKEN]', value)


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n')


class Runner:
    def __init__(self, output, executor):
        self.output, self.executor = output, executor

    def run(self, command, *, timeout=120, label=None, allow_failure=False):
        timed_out = False
        try:
            result = self.executor(command, cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired as error:
            timed_out = True
            result = subprocess.CompletedProcess(command, 124, safe_text(error.stdout), safe_text(error.stderr) + '\nCommand timed out\n')
        if label:
            (self.output / (label + '.txt')).write_text(safe_text(result.stdout) + safe_text(result.stderr))
        with (self.output / 'commands.jsonl').open('a') as log:
            log.write(json.dumps({'at': now(), 'command': command, 'exitCode': result.returncode, 'timedOut': timed_out}) + '\n')
        require(allow_failure or result.returncode == 0, command[0] + ' operation failed' + ('; see ' + label + '.txt' if label else ''))
        return result

    def inspect(self, reference, platform):
        result = self.run(['docker', 'image', 'inspect', '--platform', platform, '--format', '{{json .}}', reference], allow_failure=True)
        if result.returncode and re.search(r'(?:^|\n|: )unknown flag: --platform(?:\r?\n|$)', result.stderr or ''):
            result = self.run(['docker', 'image', 'inspect', '--format', '{{json .}}', reference], allow_failure=True)
        require(result.returncode == 0, 'Image inspection failed')
        actual = json.loads(result.stdout)
        digest = resolve_configuration_digest(actual, reference, platform, self.run)
        if actual.get('Descriptor') is None:
            actual['Descriptor'] = {}
        if actual['Descriptor'].get('annotations') is None:
            actual['Descriptor']['annotations'] = {}
        actual['Descriptor']['annotations']['config.digest'] = digest
        return actual


def execute(manifest_path, output, pull, *, executor=subprocess.run):
    manifest_path, output = Path(manifest_path).resolve(), Path(output).resolve()
    require(not output.exists(), 'Use a fresh verification output directory')
    output.mkdir(parents=True)
    result = {'status': 'failed', 'startedAt': now(), 'manifest': str(manifest_path), 'pull': pull, 'verifiedImages': []}
    try:
        raw = manifest_path.read_bytes()
        result['manifestSha256'] = hashlib.sha256(raw).hexdigest()
        data = validate_manifest(json.loads(raw), pull)
        result.update(platform=data['platform'], source=data['source'], repositoryPrefix=data['repositoryPrefix'], tag=data['tag'])
        runner = Runner(output, executor)
        if pull:
            absent = []
            for image in data['images']:
                inspected = runner.run(['docker', 'image', 'inspect', '--format', '{{json .}}', image['reference']], allow_failure=True)
                require(inspected.returncode != 0, 'Published digest reference is already cached; use a fresh consumer')
                require(re.search(r'(?:No such image|No such object)', inspected.stderr or '', re.IGNORECASE), 'Could not establish digest absence; Docker inspection failed')
                absent.append(image['reference'])
            result['initiallyAbsentReferences'] = absent
        measurements = output / 'measurements'
        measurements.mkdir()
        measured_images = []
        for image in data['images']:
            reference = image['reference'] if pull else image['localReference']
            if pull:
                runner.run(['docker', 'pull', '--platform', data['platform'], reference], timeout=600, label='pull-' + image['service'])
            actual = runner.inspect(reference, data['platform'])
            validate_inspection(actual, data, image)
            inspection_file = 'inspect-' + image['service'] + '.json'
            write_json(measurements / inspection_file, safe_inspection(actual, image.get('reference') if pull else None))
            measured_images.append({'service': image['service'], 'id': actual['Id'], 'os': actual['Os'],
                                    'architecture': actual['Architecture'], 'sizeBytes': actual['Size'],
                                    'configUser': actual['Config']['User'], 'rawInspection': inspection_file})
            result['verifiedImages'].append({'service': image['service'], 'reference': reference, 'id': actual['Id'],
                                             'configDigest': config_digest(actual), 'repositoryDigest': image.get('reference') if pull else None,
                                             'verifiedAt': now()})
        write_json(measurements / 'images-distroless.json', {'mode': 'distroless', 'status': 'passed', 'completedAt': now(),
                                                          'platform': data['platform'], 'source': data['source'], 'images': measured_images})
        runner.run([sys.executable, str(ROOT / 'scripts/test-containers.py'), '--mode', 'distroless', '--measurements', str(measurements),
                    '--output', str(output / 'runtime')], timeout=900, label='runtime-checks')
        runtime = json.loads((output / 'runtime/result.json').read_text())
        require(runtime.get('status') == 'passed', 'Existing lifecycle and six-service checks did not pass')
        require(hashlib.sha256(manifest_path.read_bytes()).hexdigest() == result['manifestSha256'], 'Release manifest changed during verification')
        result['status'] = 'passed'
    except Exception as error:
        result['error'] = safe_text(type(error).__name__ + ': ' + str(error))
    finally:
        result['completedAt'] = now()
        write_json(output / 'result.json', result)
    require(result['status'] == 'passed', result.get('error', 'Release verification failed'))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--pull', action='store_true', help='Pull each published digest into a consumer where those digest references are absent')
    args = parser.parse_args()
    execute(args.manifest, args.output, args.pull)
    print('PASS: ' + ('published' if args.pull else 'candidate') + ' six-image identities, lifecycles and both six-service scenarios')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, VerificationError) as error:
        print('FAIL: ' + safe_text(error), file=sys.stderr)
        sys.exit(1)
