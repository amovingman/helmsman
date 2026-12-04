#!/usr/bin/env python3
"""Full local ARM64 monitoring/capacity recovery replay; never native AMD64 proof.

Run through the disposable Colima wrapper, which owns VM cleanup and retained
demo restoration. This core leaves its owned fixture/cluster for that cleanup.
"""
import argparse
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shlex
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('mac_performance', ROOT / 'scripts/run-performance.py')
PERF = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(PERF)
MON, RUNTIME = PERF.MON, PERF.RUNTIME
BOOT, OBSERVE, require = RUNTIME.BOOT, RUNTIME.OBSERVE, RUNTIME.require
PLACEMENT = 'ARM64 Mac runs k6 and headless Chrome; native ARM64 Colima VM runs kind and monitoring on the same laptop; not native AMD64'


def sha256(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):value.update(block)
    return value.hexdigest()


def validate_context(environment, system, architecture, root=ROOT):
    require(system == 'Darwin' and architecture in {'arm64', 'aarch64'}, 'This replay requires a native ARM64 Mac')
    root = root.resolve()
    require(root.name == 'checkout' and root.parent.parent.name == '.cache' and
            re.fullmatch(r'local-reproduction-[a-f0-9]+', root.parent.name), 'Use the independent disposable checkout wrapper')
    forbidden = [key for key, value in environment.items() if value and
                 (key in {'CI', 'DOCKER_CONTEXT', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'} or
                  key.upper().endswith('_PROXY') or key.startswith(('GITHUB_', 'GHCR_', 'AWS_', 'K6_')))]
    require(not forbidden, 'Discard inherited CI, registry, cloud, proxy and k6 settings before local replay')
    home = Path(environment.get('HOME', ''))
    require(home.is_absolute() and '..' not in home.parts, 'An absolute local home directory is required')
    prefix = str(home / '.colima')
    socket = environment.get('DOCKER_HOST', '')
    require(re.fullmatch(re.escape('unix://' + prefix) + r'/helmsman-repro-[a-z0-9][a-z0-9-]{0,55}/docker\.sock', socket),
            'Use only the disposable local Colima Unix socket, never a retained or remote engine')


def local_images(state, revision):
    fingerprint = state.get('sourceFingerprint', '')
    require(state.get('verificationGitSha') == revision and re.fullmatch(r'[a-f0-9]{40}', revision) and
            re.fullmatch(r'[a-f0-9]{64}', fingerprint) and state.get('imageArchitecture') == 'arm64',
            'Local images must match the exact ARM64 source candidate')
    tag = 'gitops-arm64-' + fingerprint[:12]
    rows = state.get('images', [])
    require(state.get('tag') == tag and len(rows) == 6 and
            {row.get('service') for row in rows} == set(OBSERVE.SERVICES), 'Expected exactly six source-versioned images')
    result = {}
    for row in rows:
        name, digest = row['service'], row.get('configDigest', '')
        require(row.get('architecture') == 'arm64' and row.get('reference') == 'helmsman/' + name + ':' + tag and
                re.fullmatch(r'sha256:[a-f0-9]{64}', digest), 'Invalid local immutable source identity: ' + name)
        result[name] = dict(row, platform='linux/arm64', digest=digest, sourceGitSha=revision, sourceFingerprint=fingerprint)
    return result


def attest_local_image(image, inspection):
    # verify_images first binds this configuration ID to the full source label.
    status = inspection.get('status', {});spec = inspection.get('info', {}).get('imageSpec', {})
    fingerprint = image['sourceFingerprint'];tag = 'docker.io/' + image['reference']
    require(re.fullmatch(r'[a-f0-9]{64}', fingerprint) and image['reference'] ==
            'helmsman/' + image['service'] + ':gitops-arm64-' + fingerprint[:12] and
            status.get('id') == image['configDigest'] and isinstance(status.get('repoTags'), list) and tag in status['repoTags'] and
            spec.get('architecture') == 'arm64' and spec.get('os') == 'linux' and
            spec.get('config', {}).get('Labels', {}).get('io.helmsman.gitops.inputs') == fingerprint,
            'Node image does not match its verified ARM64 source/configuration: ' + image['service'])
    aliases = status.get('repoDigests', [])
    require(isinstance(aliases, list) and all(isinstance(alias, str) and re.fullmatch(
            r'[a-z0-9][a-z0-9.-]*(?::[0-9]+)?(?:/[a-z0-9][a-z0-9._-]*)+@sha256:[a-f0-9]{64}', alias) and
            ('.' in alias.split('/')[0] or ':' in alias.split('/')[0] or alias.startswith('localhost/'))
            for alias in aliases), 'Node returned a malformed immutable repository digest')
    return {'service': image['service'], 'repoTag': tag, 'configDigest': image['configDigest'],
            'sourceFingerprint': fingerprint, 'repoDigests': sorted(set(aliases))}


class MacRuntime(RUNTIME.Runtime):
    def __init__(self, output, chrome_binary):
        super().__init__(output)
        self.chrome_binary = chrome_binary.resolve()
        self.meta.update(nativeAmd64GateClosed=False, hostedExecution=False, awsResourcesCreated=False,
                         scope='Local ARM64 monitoring/HPA/capacity and ingress recovery; not the native AMD64 release gate',
                         executionEnvironment=PLACEMENT)

    def prepare_browser(self):
        require(self.chrome_binary.is_file() and os.access(self.chrome_binary, os.X_OK), 'An executable native headless Chrome binary is required')
        kind = self.run(['file', str(self.chrome_binary)], 'browser-architecture', 20)
        require('Mach-O' in kind and 'arm64' in kind, 'Browser must contain native macOS ARM64 code')
        directory = ROOT / '.tools/mac-browser';directory.mkdir(parents=True, exist_ok=True)
        shim = directory / 'google-chrome'
        shim.write_text('#!/bin/sh\nexec ' + shlex.quote(str(self.chrome_binary)) + ' "$@"\n');shim.chmod(0o700)
        self.env['PATH'] = str(directory) + os.pathsep + self.env['PATH'];os.environ['PATH'] = self.env['PATH']
        self.meta['browser'] = {'binarySha256': sha256(self.chrome_binary), 'architecture': 'darwin-arm64',
                                'version': self.run([str(self.chrome_binary), '--version'], 'browser-version', 30)}

    def open(self):
        validate_context(self.env, platform.system(), platform.machine())
        require((ROOT / '.git').is_dir(), 'An independent full source clone is required')
        require(not (BOOT.STATE / 'fixture.json').exists(), 'Fresh local fixture state required')
        owner = json.loads((BOOT.LOCAL.STATE / 'owner.json').read_text())
        require(owner.get('nodeId') and not owner.get('creationPending'), 'Wrapper must settle owned kind creation first')
        projection = '{"ID":{{json .ID}},"Architecture":{{json .Architecture}},"NCPU":{{.NCPU}},"MemTotal":{{.MemTotal}}}'
        engine = json.loads(self.run(['docker', 'info', '--format', projection], 'engine-info', 30))
        require(engine['Architecture'] in {'arm64', 'aarch64'} and engine['ID'] == owner['engineId'], 'Owned native ARM64 engine required')
        self.owner = BOOT.LOCAL.owned_cluster()
        self.checkout = self.run(['git', 'rev-parse', 'HEAD'], 'checkout-sha')
        require(self.run(['git', 'rev-parse', '--show-toplevel'], 'checkout-root') == str(ROOT), 'Independent source root differs')
        require(not self.run(['git', 'status', '--porcelain'], 'checkout-status'), 'Commit the source candidate before replay')
        require(self.run(['git', 'rev-parse', '--is-shallow-repository'], 'history') == 'false', 'Full Git history required')
        self.meta.update(checkoutGitSha=self.checkout, generator={'placement': 'native Mac host, outside Colima',
                         'architecture': platform.machine(), 'logicalCPUs': os.cpu_count(),
                         'memoryBytes': int(self.run(['sysctl', '-n', 'hw.memsize'], 'host-memory', 20))},
                         dockerVM={'architecture': engine['Architecture'], 'logicalCPUs': engine['NCPU'], 'memoryBytes': engine['MemTotal']})
        self.prepare_browser()
        for name, args in [('docker', ['docker', 'version', '--format', '{{.Server.Version}}']), ('kind', ['kind', 'version']),
                           ('k6', ['k6', 'version']), ('helm', ['helm', 'version', '--short']), ('git', ['git', '--version'])]:
            self.run(args, 'version-' + name, 30)
        self.run(['bash', 'scripts/local-cluster.sh', 'up'], 'local-bootstrap', 1500)
        BOOT.require_application_namespace(self.owner)
        self.run(['bash', 'scripts/bootstrap-argocd.sh', 'install', '--output', str(self.output / 'bootstrap-install')], 'argocd-install', 900)
        self.run(['bash', 'scripts/bootstrap-argocd.sh', 'images', '--output', str(self.output / 'bootstrap-images')], 'source-images', 1500)
        state = json.loads((BOOT.STATE / 'images.json').read_text())
        BOOT.verify_images(state, self.owner)
        self.images = local_images(state, self.checkout);self.write('images.json', self.images)
        self.attest_images()
        self.repo = BOOT.STATE / ('source-monitoring-' + uuid.uuid4().hex)
        self.run(['git', 'clone', '--no-local', '--no-checkout', '--', str(ROOT), str(self.repo)], 'source-clone')
        self.git('checkout', '-B', 'main', self.checkout)
        self.git('config', 'core.hooksPath', '/dev/null');self.git('config', 'commit.gpgsign', 'false')
        values = self.repo / 'deploy/argocd/apps/values.yaml';text = values.read_text()
        require(text.count('autoscalingEnabled: false') == 1, 'Expected fixed default HPA profile')
        values.write_text(text.replace('autoscalingEnabled: false', 'autoscalingEnabled: true'))
        self.git('add', 'deploy/argocd/apps/values.yaml')
        self.git('-c', 'user.name=Helmsman Mac Replay', '-c', 'user.email=mac-replay@example.invalid', 'commit', '-m', 'test: enable local ARM64 monitoring workload profile')
        self.revision = self.git('rev-parse', 'HEAD');self.meta['profileGitSha'] = self.revision
        self.run(['python3', 'scripts/gitops-fixture.py', 'start', '--source', str(self.repo)], 'fixture-start', 900)
        self.run(['bash', 'scripts/bootstrap-argocd.sh', 'activate', '--repo-url', OBSERVE.CLUSTER_REPO,
                  '--image-mode', 'local', '--output', str(self.output / 'bootstrap-activate')], 'local-activate')
        self.runner = OBSERVE.Runner(self.output)
        self.runner.fixture = json.loads((BOOT.STATE / 'fixture.json').read_text());self.runner.repo = self.repo
        self.runner.ownership();self.runner.check_origin()
        credentials = json.loads((BOOT.LOCAL.STATE / 'credentials.json').read_text())
        self.env.update({key: credentials[key] for key in ('DEMO_PASSWORD', 'AUTH_SIGNING_KEY')})
        nodes = self.runner.get('nodes', namespace='default')['items']
        require(all(n['status']['nodeInfo']['architecture'] == 'arm64' for n in nodes), 'Every node must be ARM64')
        self.meta['nodes'] = [{'name': n['metadata']['name'], 'capacity': n['status']['capacity'],
                              'nodeInfo': {k: n['status']['nodeInfo'].get(k) for k in ('architecture', 'kubeletVersion', 'containerRuntimeVersion')}} for n in nodes]
        self.wait_apps('baseline', idle=True);self.install_monitoring()
        return self

    def verify_grafana_sqlite(self):
        owner = BOOT.LOCAL.owned_cluster()
        require(all(owner.get(key) == self.owner.get(key) for key in ('runId', 'engineId', 'nodeId')),
                'Node identity changed before Grafana journal verification')
        namespace = self.runner.get('namespace', RUNTIME.NAMESPACE, namespace='default') or {}
        require(namespace.get('metadata', {}).get('labels', {}).get('helmsman.dev/local-owner') == self.owner['runId'],
                'Grafana namespace ownership changed')
        prefix = ['kubectl', '--context', 'kind-helmsman', '--request-timeout=10s',
                  '-n', RUNTIME.NAMESPACE, 'exec', 'deployment/grafana', '--']
        expected = sha256(self.repo / 'deploy/platform/monitoring/grafana.ini')
        observed = self.run(prefix + ['sha256sum', '/etc/grafana/config/grafana.ini'],
                            'grafana-config-sha256', 20).split()
        require(observed and observed[0] == expected, 'Grafana mounted configuration differs from Git')
        # SQLite file-format bytes 18/19 are write/read versions: 2/2 means WAL.
        # https://www.sqlite.org/fileformat2.html#file_format_version_numbers
        header = self.run(prefix + ['od', '-An', '-tu1', '-j18', '-N2', '/var/lib/grafana/grafana.db'],
                          'grafana-sqlite-header', 20).split()
        require(header == ['2', '2'], 'Grafana SQLite did not activate WAL journaling')
        proof = {'verifiedAt': BOOT.now(), 'profileGitSha': self.revision,
                 'configSha256': expected, 'databasePath': '/var/lib/grafana/grafana.db',
                 'journalMode': 'wal', 'writeVersion': 2, 'readVersion': 2,
                 'scope': 'Two SQLite file-format metadata bytes only; no rows, DB copy or environment'}
        self.write('grafana-sqlite-journal-mode.json', proof);self.meta['grafanaSqlite'] = proof

    def attest_images(self):
        owner = BOOT.LOCAL.owned_cluster()
        require(all(owner.get(key) == self.owner.get(key) for key in ('runId', 'engineId', 'nodeId')),
                'Node identity changed before local image attestation')
        self.runtime_image_aliases = {}
        for name, image in self.images.items():
            inspection = json.loads(self.run(['docker', 'exec', 'helmsman-control-plane', 'crictl', 'inspecti',
                                              '-o', 'json', image['reference']], 'node-image-' + name, 30, private=True))
            self.runtime_image_aliases[name] = attest_local_image(image, inspection)
        self.write('local-image-aliases.json', self.runtime_image_aliases)

    def validate_snapshot(self, state):
        apps, deployments, pods = state;normalized = copy.deepcopy(pods);original = {}
        for pod in normalized:
            name = pod.get('metadata', {}).get('labels', {}).get('app.kubernetes.io/name')
            if name not in self.images:continue
            image = self.images[name];proof = self.runtime_image_aliases[name]
            require(proof['configDigest'] == image['configDigest'] and proof['sourceFingerprint'] == image['sourceFingerprint'] and
                    proof['repoTag'] == 'docker.io/' + image['reference'], 'Local image attestation changed')
            for status in pod.get('status', {}).get('containerStatuses', []):
                if status.get('name') != name:continue
                actual = status.get('imageID')
                candidate = re.sub(r'^(?:containerd|docker-pullable|docker)://', '', actual) if isinstance(actual, str) else None
                require(candidate in {image['configDigest'], *proof['repoDigests']}, 'Runtime image lacks an exact node attestation: ' + name)
                original[pod['metadata']['name']] = actual;status['imageID'] = image['configDigest']
        identities = RUNTIME.VERIFY.validate_snapshot(apps, deployments, normalized, self.images, self.revision, OBSERVE.CLUSTER_REPO)
        for identity in identities:
            for pod in identity['pods']:pod['imageID'] = original[pod['name']]
        return identities

    def commit(self, message, paths):
        raise RuntimeError('This capacity-only local replay does not perform image or alert-policy commits')


def run_replay(ctx):
    error = None
    ctx.meta.update(phase='capacity', nativeAmd64GateClosed=False, hostedExecution=False, awsResourcesCreated=False,
                    executionEnvironment=PLACEMENT, finalBusinessSuiteInvocations=0)
    try:
        ctx.open();MON.verify_monitoring(ctx);ctx.verify_grafana_sqlite()
        ctx.meta['testScriptSha256'] = {name: sha256(ROOT / name) for name in
            ('scripts/run-mac-performance.py', 'scripts/run-performance.py', 'scripts/performance-summary.py',
             'scripts/check-ingress-recovery.py', 'tests/k6/capacity.js', 'tests/k6/common.js')}
        try:
            ctx.meta['capacity'] = PERF.capacity(ctx)
            ctx.meta['capacity']['executionEnvironment'] = PLACEMENT
        finally:
            for relative, field in [('capacity/analysis.json', 'executionEnvironment'), ('capacity-live-capture.json', 'placement')]:
                path = ctx.output / relative
                if path.is_file():
                    evidence = json.loads(path.read_text());evidence[field] = PLACEMENT
                    OBSERVE.write_json(path, evidence)
        ctx.wait_apps('recovered-apps', idle=True, timeout=480)
        ctx.meta['ingressRecovery'] = PERF.INGRESS.wait_for_ingress(ctx)
        ctx.wait_apps('recovered-after-ingress', idle=True, timeout=120)
        ctx.meta['finalBusinessSuiteInvocations'] += 1
        ctx.run(['python3', 'scripts/verify-cluster.py', '--output', str(ctx.output / 'recovered-functional')], 'recovered-business', 300)
        require(ctx.meta['capacity']['screenshotCapturedDuringSteady'], 'Capacity is complete but measured-window dashboard capture failed')
        require(ctx.run(['git', 'rev-parse', 'HEAD'], 'final-source-sha') == ctx.checkout and
                not ctx.run(['git', 'status', '--porcelain'], 'final-source-status'), 'Source checkout changed')
        ctx.meta.update(status='passed', finalGitSha=ctx.revision)
    except Exception as caught:
        error = caught;ctx.meta['status'] = 'failed'
    finally:ctx.finish(error)
    require(error is None and ctx.meta['status'] == 'passed', 'Mac capacity/recovery replay failed; inspect preserved evidence')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--chrome-binary', type=Path, required=True)
    args = parser.parse_args()
    output = RUNTIME.UPDATE.fresh_output(args.output)
    run_replay(MacRuntime(output, args.chrome_binary))
    print('PASS: local ARM64 monitoring/capacity/ingress evidence; native AMD64 gate remains open')


if __name__ == '__main__':
    try:main()
    except (OSError, ValueError, RuntimeError) as error:
        print('FAIL: ' + OBSERVE.safe_text(error), file=sys.stderr);sys.exit(1)
