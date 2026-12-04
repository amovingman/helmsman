#!/usr/bin/env python3
"""Own a loopback-only disposable Distribution registry for publication tests.

No global Docker configuration, existing application images or Kubernetes state
is modified. HTTP is confined to this local fixture; GHCR uses HTTPS.
https://distribution.github.io/distribution/about/deploying/#run-a-local-registry
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
import uuid

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / '.cache/helmsman-publication'
STATE_FILE = STATE / 'registry.json'
SPEC = importlib.util.spec_from_file_location('publication_registry_local', ROOT / 'scripts/local-cluster.py')
LOCAL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LOCAL)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def operation_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / '.registry.lock').open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another registry fixture operation is already running') from None
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def labels(state):
    return {'io.helmsman.publication-fixture': state['fixtureRunId'], 'app.kubernetes.io/part-of': 'helmsman'}


def validate_state(state):
    run_id = state.get('fixtureRunId', '')
    require(re.fullmatch('[a-f0-9]{32}', run_id) is not None, 'Invalid registry fixture ownership ID')
    expected = 'helmsman-registry-' + run_id
    require(state.get('containerName') == state.get('volumeName') == expected, 'Registry fixture target names differ from ownership record')
    require(isinstance(state.get('engineId'), str) and state['engineId'], 'Missing registry fixture engine identity')
    if state.get('containerId'):
        require(re.fullmatch('[a-f0-9]{64}', state['containerId']) is not None, 'Invalid registry container identity')
    if state.get('hostRegistry'):
        match = re.fullmatch(r'127\.0\.0\.1:([0-9]{1,5})', state['hostRegistry'])
        require(match is not None and 0 < int(match[1]) <= 65535, 'Registry endpoint must be loopback')
        require(state.get('repositoryPrefix') == state['hostRegistry'] + '/helmsman', 'Registry repository prefix mismatch')


def require_labels(resource, state):
    actual = resource.get('Labels', {})
    require(all(actual.get(key) == value for key, value in labels(state).items()), 'Registry resource ownership mismatch')


def verify_engine(state):
    validate_state(state)
    require(LOCAL.engine_id() == state['engineId'], 'Registry fixture Docker engine identity mismatch')


def endpoint(container):
    bindings = container.get('NetworkSettings', {}).get('Ports', {}).get('5000/tcp') or []
    require(len(bindings) == 1 and bindings[0].get('HostIp') == '127.0.0.1', 'Registry host port is not restricted to loopback')
    port = bindings[0].get('HostPort', '')
    require(re.fullmatch('[0-9]{1,5}', port) is not None and 0 < int(port) <= 65535, 'Invalid registry host port')
    return '127.0.0.1:' + port


def resource_snapshot(state):
    """Verify every extant target before cleanup mutates even one target."""
    validate_state(state)
    container = volume = None
    names = LOCAL.run(['docker', 'container', 'ls', '-aq', '--filter', 'name=^/' + state['containerName'] + '$']).split()
    if names:
        require(len(names) == 1, 'Multiple registry container identities returned')
        container = json.loads(LOCAL.run(['docker', 'inspect', state['containerName']]))[0]
        require_labels(container.get('Config', {}), state)
        require(container['Name'] == '/' + state['containerName'], 'Registry container name mismatch')
        require(not state.get('containerId') or container['Id'] == state['containerId'], 'Registry container identity mismatch')
        if container.get('State', {}).get('Running') and state.get('hostRegistry'):
            require(endpoint(container) == state['hostRegistry'], 'Registry endpoint identity changed')
    names = LOCAL.run(['docker', 'volume', 'ls', '--format', '{{.Name}}']).splitlines()
    if state['volumeName'] in names:
        volume = json.loads(LOCAL.run(['docker', 'volume', 'inspect', state['volumeName']]))[0]
        require_labels(volume, state)
        require(not state.get('volumeCreatedAt') or state['volumeCreatedAt'] == volume.get('CreatedAt'), 'Registry volume identity mismatch')
    return container, volume


def save(state):
    LOCAL.write_json(STATE_FILE, state)


def cleanup(state):
    verify_engine(state)
    container, volume = resource_snapshot(state)
    if container:
        LOCAL.run(['docker', 'rm', '--force', container['Id']])
    if volume:
        LOCAL.run(['docker', 'volume', 'rm', state['volumeName']])
    STATE_FILE.unlink(missing_ok=True)


def volume_seed():
    """Docker archive-copy sets the owned volume's numeric runtime owner.

    Only the registry mount and its empty data directory are seeded. Docker's
    archive API preserves owners with -a; no helper runs with root privileges.
    https://docs.docker.com/reference/cli/docker/container/cp/
    """
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as archive:
        for name in ('.', 'data'):
            member = tarfile.TarInfo(name)
            member.type = tarfile.DIRTYPE
            member.mode = 0o755
            member.uid = member.gid = 65532
            archive.addfile(member)
    return stream.getvalue()


def ready(host):
    opener = build_opener(ProxyHandler({}))
    for _ in range(50):
        try:
            with opener.open('http://' + host + '/v2/', timeout=1) as response:
                if response.status == 200 and response.headers.get('Docker-Distribution-Api-Version') == 'registry/2.0':
                    return
        except (URLError, TimeoutError, http.client.HTTPException, ConnectionError):
            pass
        time.sleep(0.1)
    raise RuntimeError('Registry fixture did not become ready')


def capture_startup_logs(state):
    """Capture only the owned registry's bounded logs before failure cleanup."""
    path = STATE / 'runs' / (state['fixtureRunId'] + '-startup.txt')
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        verify_engine(state)
        container, _ = resource_snapshot(state)
        if container:
            # Registry loggers commonly write stderr; LOCAL.run's log combines
            # both streams, unlike its stdout return value.
            LOCAL.run(['docker', 'logs', '--tail', '80', '--timestamps', container['Id']], timeout=10, log=path)
            path.write_text(path.read_text()[-32768:])
        else:
            path.write_text('No owned registry container was available for startup logs.\n')
    except Exception as error:
        path.write_text('Owned registry startup log capture unavailable: ' + type(error).__name__ + '\n')


def start(run_id=None):
    require(not STATE_FILE.exists(), 'A registry fixture record exists; run status or stop first')
    run_id = uuid.uuid4().hex if run_id is None else run_id
    require(re.fullmatch('[a-f0-9]{32}', run_id) is not None, 'Invalid registry fixture run ID')
    engine_id = LOCAL.engine_id()
    require(bool(engine_id), 'Docker engine identity is unavailable')
    architecture = LOCAL.run(['docker', 'info', '--format', '{{.Architecture}}']).strip()
    architecture = {'arm64': 'arm64', 'aarch64': 'arm64', 'x86_64': 'amd64', 'amd64': 'amd64'}.get(architecture)
    require(architecture is not None, 'Unsupported native registry fixture architecture')
    image = json.loads((ROOT / 'containers/registry-image.json').read_text())['image']
    require(re.fullmatch(r'registry:3\.[0-9]+\.[0-9]+@sha256:[a-f0-9]{64}', image) is not None, 'Registry image must be version/digest pinned')
    LOCAL.run(['docker', 'pull', '--platform', 'linux/' + architecture, image], timeout=300)
    image_meta = json.loads(LOCAL.run(['docker', 'image', 'inspect', image]))[0]
    require(image_meta['Os'] == 'linux' and image_meta['Architecture'] == architecture, 'Registry image platform mismatch')
    name = 'helmsman-registry-' + run_id
    state = {'fixtureRunId': run_id, 'engineId': engine_id, 'containerName': name, 'volumeName': name,
             'image': image, 'imageId': image_meta['Id'], 'platform': 'linux/' + architecture, 'createdAt': now(), 'status': 'creating'}
    # A timed-out Docker create may still create a resource; retain exact targets.
    save(state)
    label_flags = [argument for key, value in labels(state).items() for argument in ('--label', key + '=' + value)]
    try:
        require(name not in LOCAL.run(['docker', 'volume', 'ls', '--format', '{{.Name}}']).splitlines(), 'Registry volume name already exists')
        LOCAL.run(['docker', 'volume', 'create', *label_flags, name])
        volume = json.loads(LOCAL.run(['docker', 'volume', 'inspect', name]))[0]
        require_labels(volume, state)
        state['volumeCreatedAt'] = volume['CreatedAt']
        save(state)
        LOCAL.run(['docker', 'create', '--name', name, *label_flags, '--publish', '127.0.0.1:0:5000',
                   '--read-only', '--user', '65532:65532', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges=true',
                   '--tmpfs', '/tmp:rw,noexec,nosuid,size=16m', '--mount', 'type=volume,src=' + name + ',dst=/var/lib/registry',
                   '--env', 'OTEL_TRACES_EXPORTER=none', '--env', 'REGISTRY_LOG_LEVEL=info',
                   '--env', 'REGISTRY_STORAGE_FILESYSTEM_ROOTDIRECTORY=/var/lib/registry/data', image])
        container = json.loads(LOCAL.run(['docker', 'inspect', name]))[0]
        require_labels(container.get('Config', {}), state)
        state['containerId'] = container['Id']
        save(state)
        copied = subprocess.run(['docker', 'cp', '-a', '-', state['containerId'] + ':/var/lib/registry'], input=volume_seed(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        require(copied.returncode == 0, 'Seeding the owned registry volume failed')
        LOCAL.run(['docker', 'start', state['containerId']])
        container = json.loads(LOCAL.run(['docker', 'inspect', state['containerId']]))[0]
        state['hostRegistry'] = endpoint(container)
        state['repositoryPrefix'] = state['hostRegistry'] + '/helmsman'
        save(state)
        ready(state['hostRegistry'])
        require(LOCAL.engine_id() == engine_id, 'Docker engine changed during fixture creation')
        state['status'] = 'ready'
        save(state)
        return state
    except BaseException:
        capture_startup_logs(state)
        try:
            cleanup(state)
        except Exception as error:
            print('Registry cleanup incomplete; ownership record retained: ' + str(error), file=sys.stderr)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['start', 'status', 'stop'])
    parser.add_argument('--run-id', help='Optional exact 32-character hex ownership ID for start')
    args = parser.parse_args()
    if args.run_id is not None and args.command != 'start':
        parser.error('--run-id applies only to start')
    with operation_lock():
        if args.command == 'start':
            result = start(args.run_id)
        elif STATE_FILE.exists():
            result = json.loads(STATE_FILE.read_text())
            if args.command == 'stop':
                cleanup(result)
                result = {'status': 'stopped'}
            else:
                verify_engine(result)
                container, volume = resource_snapshot(result)
                result.update(running=bool(container and container.get('State', {}).get('Running')), volumeExists=bool(volume))
        else:
            result = {'status': 'absent'}
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print('Registry fixture failed: ' + str(error), file=sys.stderr)
        sys.exit(1)
