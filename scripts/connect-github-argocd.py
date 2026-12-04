#!/usr/bin/env python3
"""Prepare a repository-scoped read-only GitHub SSH credential for owned ArgoCD.

Private files stay in ignored .cache. Public deploy keys are registered using gh;
no Git push occurs. Output contains only the deploy-key ID and verification flags.
https://docs.github.com/en/rest/deploy-keys/deploy-keys
https://docs.github.com/en/rest/meta/meta
"""
import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import struct
import sys

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / '.cache/helmsman-gitops'
KEY = STATE / 'github-deploy-key'
RECORD = STATE / 'github-deploy-key.json'
REPOSITORY = 'amovingman/Helmsman'
REPO_URL = 'ssh://git@ssh.github.com:443/amovingman/Helmsman.git'
SECRET = 'helmsman-github-repository'
HOSTS = 'argocd-ssh-known-hosts-cm'
HOST = '[ssh.github.com]:443'
SPEC = importlib.util.spec_from_file_location('github_argocd_local', ROOT / 'scripts/local-cluster.py')
LOCAL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LOCAL)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def get(kind, name, private=False):
    value = LOCAL.kube('get', kind, name, '-n', 'argocd', '--ignore-not-found', '-o', 'json', private=private)
    return json.loads(value) if value.strip() else None


def api(endpoint, *, method='GET', body=None):
    command = ['gh', 'api', '--hostname', 'github.com', '--method', method,
               '-H', 'Accept: application/vnd.github+json', '-H', 'X-GitHub-Api-Version: 2026-03-10', endpoint]
    if body is not None:
        command += ['--input', '-']
    # gh owns authentication; API tokens and raw error responses are never logged.
    return json.loads(LOCAL.run(command, data=json.dumps(body) if body is not None else None, private=True))


def validate_repository(repository):
    require(repository.get('full_name') == REPOSITORY and repository.get('private') is True,
            'GitHub repository identity/private visibility mismatch')
    permissions = repository.get('permissions', {})
    require(permissions.get('admin') is True and permissions.get('push') is True,
            'Repository admin and push permissions are required to register its read-only deploy key')
    require(isinstance(repository.get('id'), int) and repository['id'] > 0, 'Missing GitHub repository ID')
    return repository['id']


def public_parts(value):
    require(isinstance(value, str) and '\n' not in value and '\r' not in value, 'Invalid public SSH key')
    parts = value.split()
    require(len(parts) == 2 and parts[0] in {'ssh-ed25519', 'ecdsa-sha2-nistp256', 'ssh-rsa'}, 'Unsupported public SSH key type')
    try:
        raw = base64.b64decode(parts[1], validate=True)
        length = struct.unpack('>I', raw[:4])[0]
        require(0 < length < 128 and raw[4:4 + length].decode() == parts[0] and len(raw) > 4 + length,
                'Public SSH key type does not match encoded data')
        if parts[0] == 'ssh-ed25519':
            position = 4 + length
            require(struct.unpack('>I', raw[position:position + 4])[0] == 32 and len(raw) == position + 36,
                    'Invalid Ed25519 public key length')
    except (ValueError, UnicodeError, struct.error):
        raise RuntimeError('Malformed public SSH key') from None
    return parts[0] + ' ' + parts[1], raw


def fingerprint(public):
    return 'SHA256:' + base64.b64encode(hashlib.sha256(public_parts(public)[1]).digest()).decode().rstrip('=')


def private_file(path):
    require(path.is_file() and not path.is_symlink(), 'Private key must be a regular non-symlink file')
    mode = path.stat()
    require(stat.S_IMODE(mode.st_mode) == 0o600 and mode.st_uid == os.getuid() and mode.st_nlink == 1,
            'Private key requires mode 0600, current user ownership, and no hardlinks')


def load_record(owner):
    require(not KEY.is_symlink() and not RECORD.is_symlink(), 'Credential paths cannot be symlinks')
    if not RECORD.exists():
        require(not KEY.exists() and not KEY.with_suffix('.pub').exists(), 'Existing deploy key has no ownership record; refusing adoption')
        return {'repository': REPOSITORY, 'ownerRunId': owner['runId'], 'engineId': owner['engineId'], 'nodeId': owner['nodeId'], 'read_only': True}
    private_file(RECORD)
    record = json.loads(RECORD.read_text())
    require(record.get('repository') == REPOSITORY and record.get('read_only') is True,
            'Deploy-key ownership record repository/scope mismatch')
    require(all(record.get(key) == owner[owner_key] for key, owner_key in [('ownerRunId', 'runId'), ('engineId', 'engineId'), ('nodeId', 'nodeId')]),
            'Deploy-key ownership record cluster mismatch')
    if KEY.exists():
        private_file(KEY)
    else:
        require(not record.get('publicFingerprint') and not record.get('keyId'), 'Recorded private key is missing; refusing replacement')
    return record


def prepare_key(record):
    if not KEY.exists():
        # Record ownership before ssh-keygen, so interrupted creation is recoverable.
        LOCAL.write_json(RECORD, record, private=True)
        LOCAL.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'helmsman-argocd', '-f', str(KEY)], private=True)
    private_file(KEY)
    derived = LOCAL.run(['ssh-keygen', '-y', '-f', str(KEY)], private=True).strip()
    # OpenSSH can append the stored key comment; GitHub matches type and blob.
    public = public_parts(' '.join(derived.split()[:2]))[0]
    require(public.startswith('ssh-ed25519 '), 'Deploy key must be Ed25519')
    digest = fingerprint(public)
    require(not record.get('publicFingerprint') or record['publicFingerprint'] == digest,
            'Private key differs from recorded public fingerprint')
    record['publicFingerprint'] = digest
    LOCAL.write_json(RECORD, record, private=True)
    return public


def list_keys():
    keys = []
    for page in range(1, 101):
        batch = api('repos/' + REPOSITORY + '/keys?per_page=100&page=' + str(page))
        require(isinstance(batch, list), 'Unexpected deploy-key response')
        keys.extend(batch)
        if len(batch) < 100:
            return keys
    raise RuntimeError('Deploy-key pagination exceeded the safety limit')


def ensure_deploy_key(public, owner_run_id, record, keys):
    matches = [key for key in keys if key.get('key', '').strip() == public]
    require(len(matches) <= 1, 'Multiple matching deploy keys returned')
    if matches:
        key = matches[0]
    else:
        require(not record.get('keyId'), 'Recorded GitHub deploy key is missing; refusing implicit replacement')
        key = api('repos/' + REPOSITORY + '/keys', method='POST',
                  body={'title': 'helmsman-argocd-' + owner_run_id, 'key': public, 'read_only': True})
    require(key.get('key', '').strip() == public and key.get('read_only') is True,
            'Matching deploy key must remain read-only')
    require(key.get('enabled') is not False, 'Matching GitHub deploy key is disabled')
    require(isinstance(key.get('id'), int) and key['id'] > 0, 'Missing GitHub deploy-key ID')
    require(not record.get('keyId') or record['keyId'] == key['id'], 'GitHub deploy-key identity mismatch')
    return key


def merge_known_hosts(existing, public_keys):
    require(isinstance(public_keys, list) and public_keys, 'GitHub metadata returned no SSH host keys')
    verified = sorted({public_parts(key)[0] for key in public_keys})
    kept = []
    for line in existing.splitlines():
        fields = line.split()
        if fields and HOST in fields[0].split(','):
            other_hosts = [name for name in fields[0].split(',') if name != HOST]
            if other_hosts:
                kept.append(','.join(other_hosts) + ' ' + ' '.join(fields[1:]))
        else:
            kept.append(line)
    return '\n'.join(kept + [HOST + ' ' + key for key in verified]) + '\n'


def owned_secret(secret, owner):
    if secret is None:
        return
    labels = secret.get('metadata', {}).get('labels', {})
    require(labels.get('helmsman.dev/local-owner') == owner['runId'] and labels.get('argocd.argoproj.io/secret-type') == 'repository',
            'Repository Secret ownership mismatch')
    data = secret.get('data', {})
    try:
        url = base64.b64decode(data.get('url', ''), validate=True).decode()
    except (ValueError, UnicodeError):
        raise RuntimeError('Repository Secret URL is malformed') from None
    require(url == REPO_URL, 'Owned repository Secret targets a different Git repository')


def prepare():
    owner = LOCAL.owned_cluster()
    namespace = get('namespace', 'argocd')
    require(namespace and namespace.get('metadata', {}).get('labels', {}).get('helmsman.dev/local-owner') == owner['runId'],
            'ArgoCD namespace ownership mismatch')
    secret = get('secret', SECRET, private=True)
    owned_secret(secret, owner)
    hosts = get('configmap', HOSTS)
    require(hosts and hosts.get('metadata', {}).get('labels', {}).get('app.kubernetes.io/part-of') == 'argocd',
            'Expected bootstrap ArgoCD SSH known-hosts ConfigMap')
    record = load_record(owner)
    repository_id = validate_repository(api('repos/' + REPOSITORY))
    require(not record.get('repositoryId') or record['repositoryId'] == repository_id, 'Recorded GitHub repository ID mismatch')
    record['repositoryId'] = repository_id
    # Verify public host metadata before any deploy-key mutation.
    known_hosts = merge_known_hosts(hosts.get('data', {}).get('ssh_known_hosts', ''), api('meta').get('ssh_keys'))
    STATE.mkdir(parents=True, exist_ok=True)
    public = prepare_key(record)
    key = ensure_deploy_key(public, owner['runId'], record, list_keys())
    record.update(keyId=key['id'], read_only=True)
    LOCAL.write_json(RECORD, record, private=True)
    # Recheck targets immediately before applying; a changed Secret cannot be adopted.
    owned_secret(get('secret', SECRET, private=True), owner)
    current_hosts = get('configmap', HOSTS)
    require(current_hosts and current_hosts['metadata']['uid'] == hosts['metadata']['uid'], 'SSH known-hosts ConfigMap identity changed')
    require(current_hosts['metadata']['resourceVersion'] == hosts['metadata']['resourceVersion'], 'SSH known-hosts ConfigMap changed; rerun safely')
    patch = {'metadata': {'resourceVersion': current_hosts['metadata']['resourceVersion']}, 'data': {'ssh_known_hosts': known_hosts}}
    LOCAL.kube('patch', 'configmap', HOSTS, '-n', 'argocd', '--type=merge', '--patch', json.dumps(patch), private=True)
    document = {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': SECRET, 'namespace': 'argocd',
                'labels': {'argocd.argoproj.io/secret-type': 'repository', 'helmsman.dev/local-owner': owner['runId']}},
                'type': 'Opaque', 'stringData': {'type': 'git', 'url': REPO_URL, 'sshPrivateKey': KEY.read_text(), 'insecure': 'false', 'insecureIgnoreHostKey': 'false'}}
    # create refuses a racing foreign Secret. replace uses resourceVersion for existing owned Secret.
    current_secret = get('secret', SECRET, private=True)
    owned_secret(current_secret, owner)
    if current_secret:
        document['metadata']['resourceVersion'] = current_secret['metadata']['resourceVersion']
    LOCAL.kube('replace' if current_secret else 'create', '-f', '-', data=json.dumps(document), private=True)
    return {'keyId': key['id'], 'readOnly': True, 'hostVerification': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['prepare'])
    args = parser.parse_args()
    os.environ['PATH'] = str(ROOT / '.tools/platform/bin') + os.pathsep + os.environ.get('PATH', '')
    os.environ['KUBECONFIG'] = str(LOCAL.KUBECONFIG)
    with LOCAL.operation_lock():
        result = prepare()
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print('GitHub ArgoCD credential preparation failed: ' + str(error), file=sys.stderr)
        sys.exit(1)
