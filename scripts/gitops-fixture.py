#!/usr/bin/env python3
"""Own a disposable smart-HTTP Git remote for local ArgoCD integration tests."""
import argparse
from contextlib import nullcontext
import hashlib
import importlib.util
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location('helmsman_local_cluster', ROOT / 'scripts/local-cluster.py')
local = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(local)
STATE = ROOT / '.cache/helmsman-gitops'
STATE_FILE = STATE / 'fixture.json'
NAMESPACE = 'helmsman-git'
CLUSTER_URL = 'http://helmsman-git.helmsman-git.svc.cluster.local/helmsman.git'


def labels(state):
    return {'helmsman.dev/local-owner': state['ownerRunId'], 'helmsman.dev/git-fixture': state['fixtureId']}


def require_labels(resource, state):
    actual = resource.get('Labels') or resource.get('metadata', {}).get('labels', {})
    if any(actual.get(key) != value for key, value in labels(state).items()):
        raise RuntimeError('Git fixture resource ownership mismatch')


def verify_owner(state):
    owner = local.owned_cluster()
    if any(state.get(key) != owner.get(owner_key) for key, owner_key in [('ownerRunId', 'runId'), ('engineId', 'engineId'), ('nodeId', 'nodeId')]):
        raise RuntimeError('Git fixture cluster ownership mismatch')
    return owner


def namespace():
    output = local.kube('get', 'namespace', NAMESPACE, '--ignore-not-found', '-o', 'json')
    return json.loads(output) if output.strip() else None


def resource_snapshot(state):
    """Verify every target before cleanup can mutate even one of them."""
    container = None
    names = local.run(['docker', 'container', 'ls', '-aq', '--filter', 'name=^/' + state['containerName'] + '$']).split()
    if names:
        container = json.loads(local.run(['docker', 'inspect', state['containerName']]))[0]
        require_labels(container.get('Config', {}), state)
        if container.get('Name') != '/' + state['containerName'] or (state.get('containerId') and container['Id'] != state['containerId']):
            raise RuntimeError('Git fixture container identity mismatch')
    volume = None
    volumes = local.run(['docker', 'volume', 'ls', '--format', '{{.Name}}']).splitlines()
    if state['volumeName'] in volumes:
        volume = json.loads(local.run(['docker', 'volume', 'inspect', state['volumeName']]))[0]
        require_labels(volume, state)
        if state.get('volumeCreatedAt') and state['volumeCreatedAt'] != volume.get('CreatedAt'):
            raise RuntimeError('Git fixture volume identity mismatch')
    ns = namespace()
    if ns:
        require_labels(ns, state)
        if state.get('namespaceUid') and state['namespaceUid'] != ns['metadata']['uid']:
            raise RuntimeError('Git fixture namespace identity mismatch')
    return container, volume, ns


def cleanup(state):
    verify_owner(state)
    container, volume, ns = resource_snapshot(state)
    if ns:
        local.kube('delete', 'namespace', NAMESPACE, '--wait=true', '--timeout=90s', timeout=110)
    if container:
        local.run(['docker', 'rm', '--force', container['Id']])
    if volume:
        local.run(['docker', 'volume', 'rm', state['volumeName']])
    STATE_FILE.unlink(missing_ok=True)


def validate_source(source):
    source = source.resolve()
    # Test commits must never touch the actual checkout or push to its origin.
    if not source.is_relative_to(STATE.resolve()) or source == STATE.resolve():
        raise RuntimeError('Source must be an ignored snapshot working tree under .cache/helmsman-gitops/')
    private_git = source / '.git'
    if not private_git.is_dir() or private_git.is_symlink():
        raise RuntimeError('Source must have private Git metadata; linked worktrees are not supported')
    git_dir = Path(local.run(['git', '-C', str(source), 'rev-parse', '--absolute-git-dir']).strip()).resolve()
    common_dir = Path(local.run(['git', '-C', str(source), 'rev-parse', '--path-format=absolute', '--git-common-dir']).strip()).resolve()
    if git_dir != private_git.resolve() or common_dir != git_dir or not git_dir.is_relative_to(source):
        raise RuntimeError('Source must have private Git metadata; shared Git config is not supported')
    top = Path(local.run(['git', '-C', str(source), 'rev-parse', '--show-toplevel']).strip()).resolve()
    if top != source or local.run(['git', '-C', str(source), 'symbolic-ref', '--short', 'HEAD']).strip() != 'main':
        raise RuntimeError('Source must be its own Git working tree on branch main')
    if local.run(['git', '-C', str(source), 'status', '--porcelain']).strip():
        raise RuntimeError('Commit the snapshot before starting its Git fixture')
    local.run(['git', '-C', str(source), 'rev-parse', '--verify', 'HEAD'])
    return source


def repository_tar(bare):
    stream = io.BytesIO()
    def owned(member):
        if not (member.isdir() or member.isfile()) or member.issym() or member.islnk():
            raise RuntimeError('Bare repository archive cannot contain links or special files')
        member.uid = member.gid = 65532
        member.uname = member.gname = ''
        return member
    with tarfile.open(fileobj=stream, mode='w') as archive:
        archive.add(bare, arcname='helmsman.git', filter=owned)
    return stream.getvalue()


def service_objects(state, address):
    address = ipaddress.ip_address(address)
    if address.version != 4 or address.is_loopback or address.is_unspecified or address.is_multicast or not address.is_private:
        raise RuntimeError('Git fixture endpoint must be a private Docker bridge IPv4 address')
    metadata = {'name': 'helmsman-git', 'namespace': NAMESPACE, 'labels': labels(state)}
    service = {'apiVersion': 'v1', 'kind': 'Service', 'metadata': metadata, 'spec': {'ports': [{'name': 'http', 'port': 80, 'targetPort': 8080, 'protocol': 'TCP'}]}}
    endpoint_labels = {**labels(state), 'kubernetes.io/service-name': 'helmsman-git', 'endpointslice.kubernetes.io/managed-by': 'helmsman-gitops'}
    endpoints = {'apiVersion': 'discovery.k8s.io/v1', 'kind': 'EndpointSlice', 'metadata': {**metadata, 'labels': endpoint_labels}, 'addressType': 'IPv4', 'ports': [{'name': 'http', 'port': 8080, 'protocol': 'TCP'}], 'endpoints': [{'addresses': [str(address)], 'conditions': {'ready': True}}]}
    return [service, endpoints]


def save(state):
    local.write_json(STATE_FILE, state)


def start(source):
    if STATE_FILE.exists():
        raise RuntimeError('A Git fixture ownership record exists; run status or stop first')
    source = validate_source(source)
    owner = local.owned_cluster()
    app = json.loads(local.kube('get', 'namespace', 'helmsman', '-o', 'json'))
    if app.get('metadata', {}).get('labels', {}).get('helmsman.dev/local-owner') != owner['runId']:
        raise RuntimeError('Application namespace ownership mismatch')
    if namespace():
        raise RuntimeError('Git fixture namespace already exists without a matching ownership record')
    architecture = local.run(['docker', 'info', '--format', '{{.Architecture}}']).strip()
    platform = {'aarch64': 'linux/arm64', 'arm64': 'linux/arm64', 'x86_64': 'linux/amd64', 'amd64': 'linux/amd64'}.get(architecture)
    if not platform:
        raise RuntimeError('Unsupported native Docker architecture')
    build_context = ROOT / 'tests/gitops-fixture'
    base = json.loads((ROOT / 'containers/base-images.json').read_text())['go']
    files = {name: (build_context / name).read_text() for name in ['Dockerfile', 'go.mod', 'main.go']}
    source_hash = hashlib.sha256(json.dumps({'files': files, 'base': base, 'platform': platform}, sort_keys=True).encode()).hexdigest()
    image = 'helmsman/git-fixture:' + source_hash[:20]
    local.run(['docker', 'buildx', 'build', '--platform', platform, '--load', '--build-arg', 'GO_IMAGE=' + base, '--tag', image, str(build_context)], timeout=600)
    image_meta = json.loads(local.run(['docker', 'image', 'inspect', image]))[0]
    if image_meta['Architecture'] != platform.split('/')[1] or image_meta['Os'] != 'linux':
        raise RuntimeError('Fixture image platform mismatch')
    fixture_id = uuid.uuid4().hex
    state = {'fixtureId': fixture_id, 'sourcePath': str(source), 'ownerRunId': owner['runId'], 'engineId': owner['engineId'], 'nodeId': owner['nodeId'], 'containerName': 'helmsman-git-' + fixture_id, 'volumeName': 'helmsman-git-' + fixture_id, 'clusterRepoURL': CLUSTER_URL, 'createdAt': local.now(), 'image': image, 'imageId': image_meta['Id'], 'platform': platform, 'status': 'creating'}
    # Record exact target names before create; timeouts can still create objects.
    save(state)
    label_flags = [part for key, value in labels(state).items() for part in ['--label', key + '=' + value]]
    try:
        # Unique names plus create (rather than reuse) prohibit silent adoption.
        if local.run(['docker', 'volume', 'ls', '--format', '{{.Name}}']).splitlines().count(state['volumeName']):
            raise RuntimeError('Fixture volume name already exists')
        local.run(['docker', 'volume', 'create', *label_flags, state['volumeName']])
        volume = json.loads(local.run(['docker', 'volume', 'inspect', state['volumeName']]))[0]
        require_labels(volume, state)
        state['volumeCreatedAt'] = volume['CreatedAt']
        save(state)
        local.run(['docker', 'create', '--name', state['containerName'], *label_flags, '--network', 'kind', '--publish', '127.0.0.1:0:8080', '--read-only', '--user', '65532:65532', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges=true', '--mount', 'type=volume,src=' + state['volumeName'] + ',dst=/var/git', image_meta['Id']])
        container = json.loads(local.run(['docker', 'inspect', state['containerName']]))[0]
        require_labels(container.get('Config', {}), state)
        state['containerId'] = container['Id']
        save(state)
        with tempfile.TemporaryDirectory(prefix='bare-', dir=STATE) as temporary:
            bare = Path(temporary) / 'helmsman.git'
            local.run(['git', 'clone', '--bare', '--no-local', str(source), str(bare)])
            local.run(['git', '--git-dir', str(bare), 'config', 'http.receivepack', 'true'])
            # Docker's archive copy preserves numeric owner IDs with -a.
            # https://docs.docker.com/reference/cli/docker/container/cp/
            copied = subprocess.run(['docker', 'cp', '-a', '-', state['containerId'] + ':/var/git'], input=repository_tar(bare), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            if copied.returncode:
                raise RuntimeError('Seeding the Git fixture failed: ' + copied.stderr.decode(errors='replace')[-1200:])
        local.run(['docker', 'start', state['containerId']])
        container = json.loads(local.run(['docker', 'inspect', state['containerId']]))[0]
        bindings = container['NetworkSettings']['Ports']['8080/tcp']
        if len(bindings) != 1 or bindings[0]['HostIp'] != '127.0.0.1' or not re.fullmatch(r'[0-9]+', bindings[0]['HostPort']):
            raise RuntimeError('Git fixture host port is not restricted to loopback')
        state['hostRepoURL'] = 'http://127.0.0.1:' + bindings[0]['HostPort'] + '/helmsman.git'
        state['containerAddress'] = container['NetworkSettings']['Networks']['kind']['IPAddress']
        save(state)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for attempt in range(50):
            try:
                with opener.open(state['hostRepoURL'].replace('/helmsman.git', '/healthz'), timeout=1) as response:
                    if response.status == 200:
                        break
            except (urllib.error.URLError, TimeoutError):
                time.sleep(0.1)
        else:
            raise RuntimeError('Git fixture did not become ready')
        ns = {'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': NAMESPACE, 'labels': labels(state)}}
        local.kube('create', '-f', '-', data=json.dumps(ns))
        current = namespace()
        require_labels(current, state)
        state['namespaceUid'] = current['metadata']['uid']
        save(state)
        objects = service_objects(state, state['containerAddress'])
        local.kube('create', '-f', '-', data=json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': objects}))
        remote_names = local.run(['git', '-C', str(source), 'remote']).splitlines()
        command = ['git', '-C', str(source), 'remote', 'set-url' if 'origin' in remote_names else 'add', 'origin', state['hostRepoURL']]
        local.run(command)
        head = local.run(['git', '-C', str(source), 'rev-parse', 'HEAD']).strip()
        advertised = local.run(['git', '-C', str(source), 'ls-remote', state['hostRepoURL'], 'refs/heads/main'])
        if advertised.split()[0] != head:
            raise RuntimeError('Fixture HTTP Git remote does not match snapshot revision')
        state['status'] = 'ready'
        save(state)
        return state
    except BaseException:
        try:
            cleanup(state)
        except Exception as cleanup_error:
            print('Fixture cleanup incomplete; retained ownership record: ' + str(cleanup_error), file=sys.stderr)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['start', 'status', 'stop'])
    parser.add_argument('--source', type=Path)
    args = parser.parse_args()
    if args.command == 'start' and not args.source:
        parser.error('start requires --source')
    if args.command != 'start' and args.source:
        parser.error('--source applies only to start')
    os.environ['PATH'] = str(ROOT / '.tools/platform/bin') + os.pathsep + os.environ.get('PATH', '')
    os.environ['KUBECONFIG'] = str(local.KUBECONFIG)
    with local.operation_lock() if args.command != 'status' else nullcontext():
        if args.command == 'start':
            result = start(args.source)
        elif STATE_FILE.exists():
            result = json.loads(STATE_FILE.read_text())
            if args.command == 'stop':
                cleanup(result)
                result = {'status': 'stopped'}
            else:
                verify_owner(result)
                container, volume, ns = resource_snapshot(result)
                result = {**result, 'running': bool(container and container.get('State', {}).get('Running')), 'volumeExists': bool(volume), 'namespaceExists': bool(ns)}
        else:
            result = {'status': 'absent'}
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, subprocess.TimeoutExpired, KeyError, ValueError) as error:
        print('FAIL: ' + str(error), file=sys.stderr)
        sys.exit(1)
