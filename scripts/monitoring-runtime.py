#!/usr/bin/env python3
"""Owned native CI environment shared by monitoring and local evidence gates."""
import base64
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import platform
import secrets
import subprocess
import time
import traceback
from urllib.request import Request, urlopen
import uuid

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('monitoring_scaling', ROOT / 'scripts/capture-scaling.py')
SCALING = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SCALING)
LIVE, BOOT, OBSERVE, UPDATE, VERIFY = SCALING.LIVE, SCALING.BOOT, SCALING.OBSERVE, SCALING.UPDATE, SCALING.VERIFY
require = OBSERVE.require
NAMESPACE = 'helmsman-monitoring'


class Runtime:
    def __init__(self, output):
        self.output = output
        self.env = dict(os.environ)
        self.env.update(PATH=str(ROOT / '.tools/platform/bin') + os.pathsep + self.env.get('PATH', ''),
                        KUBECONFIG=str(BOOT.LOCAL.KUBECONFIG))
        os.environ.update(PATH=self.env['PATH'], KUBECONFIG=self.env['KUBECONFIG'])
        self.password = secrets.token_hex(32)
        self.commands, self.forwards = [], []
        self.meta = {'schemaVersion': 1, 'status': 'failed', 'startedAt': BOOT.now()}
        self.prom_url, self.grafana_url = 'http://127.0.0.1:9091', 'http://127.0.0.1:3001'

    def safe(self, value):
        value = str(value)
        values = [self.password, *[self.env.get(k) for k in ('GHCR_TOKEN', 'DEMO_PASSWORD', 'AUTH_SIGNING_KEY')]]
        values.append(base64.b64encode(('admin:' + self.password).encode()).decode())
        if self.env.get('GHCR_TOKEN'):
            values.append(base64.b64encode((self.env.get('GHCR_USERNAME', '') + ':' + self.env['GHCR_TOKEN']).encode()).decode())
        for secret in values:
            if secret:value = value.replace(secret, '[REDACTED]')
        return OBSERVE.safe_text(value)

    def write(self, name, value):
        OBSERVE.write_json(self.output / name, value)

    def run(self, command, label, timeout=180, *, private=False):
        record = {'command': command, 'startedAt': BOOT.now()};self.commands.append(record)
        try:
            result = subprocess.run(command, cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=timeout)
            record['exitCode'] = result.returncode
            text = result.stdout + result.stderr
        except subprocess.TimeoutExpired as error:
            def decoded(value):return value.decode(errors='replace') if isinstance(value, bytes) else (value or '')
            text = decoded(error.stdout) + decoded(error.stderr)
            record.update(exitCode=None, timedOut=True)
        record['completedAt'] = BOOT.now()
        (self.output / (label + '.txt')).write_text('Private output omitted\n' if private else self.safe(text))
        require(record.get('exitCode') == 0 and not record.get('timedOut'), label + ' failed; see safe output')
        return result.stdout.strip()

    def git(self, *args):
        return self.run(['git', '-C', str(self.repo), *args], 'git-' + str(len(self.commands)))

    def open(self):
        require(self.env.get('GITHUB_REF') in {'refs/heads/main', 'refs/heads/codex/monitoring-gate'}, 'Use the trusted monitoring workflow')
        LIVE.validate_context(dict(self.env, GITHUB_REF='refs/heads/main'), platform.machine())
        require(not (BOOT.LOCAL.STATE / 'owner.json').exists() and not (BOOT.STATE / 'fixture.json').exists(),
                'Fresh CI runner required; preserve existing environments')
        require(self.run(['docker', 'info', '--format', '{{.Architecture}}'], 'engine-architecture') in {'x86_64', 'amd64'}, 'Native AMD64 engine required')
        self.checkout = self.run(['git', 'rev-parse', 'HEAD'], 'checkout-sha')
        require(not self.run(['git', 'status', '--porcelain'], 'checkout-status'), 'Clean source checkout required')
        require(self.run(['git', 'rev-parse', '--is-shallow-repository'], 'history') == 'false', 'Full Git history required')
        self.images = VERIFY.expected_images(ROOT, self.checkout, 'amd64')
        self.meta.update(checkoutGitSha=self.checkout, generator={'placement': 'same native host as kind', 'logicalCPUs': os.cpu_count(),
                         'memoryBytes': os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES'), 'architecture': platform.machine()})
        self.write('images.json', self.images)
        for name, args in [('docker', ['docker', 'version', '--format', '{{.Server.Version}}']), ('kind', ['kind', 'version']),
                           ('k6', ['k6', 'version']), ('helm', ['helm', 'version', '--short']), ('git', ['git', '--version'])]:
            self.run(args, 'version-' + name)
        print('bootstrap: fresh owned native cluster', flush=True)
        self.run(['bash', 'scripts/local-cluster.sh', 'up'], 'local-bootstrap', 1500)
        self.owner = BOOT.LOCAL.owned_cluster();BOOT.require_application_namespace(self.owner)
        secret = {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': LIVE.SECRET_NAME, 'namespace': 'helmsman',
                  'labels': {'helmsman.dev/local-owner': self.owner['runId']}}, 'type': 'kubernetes.io/dockerconfigjson',
                  'stringData': {'.dockerconfigjson': json.dumps({'auths': {'ghcr.io': {'auth': base64.b64encode(
                      (self.env['GHCR_USERNAME'] + ':' + self.env['GHCR_TOKEN']).encode()).decode()}}})}}
        require(not BOOT.LOCAL.kube('get', 'secret', LIVE.SECRET_NAME, '-n', 'helmsman', '--ignore-not-found', '-o', 'name').strip(), 'Pull Secret already exists')
        BOOT.LOCAL.kube('create', '-f', '-', data=json.dumps(secret), private=True)
        self.run(['bash', 'scripts/bootstrap-argocd.sh', 'install', '--output', str(self.output / 'bootstrap-install')], 'argocd-install', 900)
        self.repo = BOOT.STATE / ('source-monitoring-' + uuid.uuid4().hex)
        self.run(['git', 'clone', '--no-local', '--no-checkout', '--', str(ROOT), str(self.repo)], 'source-clone')
        self.git('checkout', '-B', 'main', self.checkout)
        self.git('config', 'core.hooksPath', '/dev/null');self.git('config', 'commit.gpgsign', 'false')
        values = self.repo / 'deploy/argocd/apps/values.yaml'
        text = values.read_text();require(text.count('autoscalingEnabled: false') == 1, 'Expected fixed default profile')
        values.write_text(text.replace('autoscalingEnabled: false', 'autoscalingEnabled: true'))
        self.git('add', 'deploy/argocd/apps/values.yaml')
        self.git('-c', 'user.name=Helmsman Monitoring', '-c', 'user.email=monitoring@example.invalid', 'commit', '-m', 'test: enable native monitoring workload profile')
        self.revision = self.git('rev-parse', 'HEAD')
        self.meta['profileGitSha'] = self.revision
        self.run(['python3', 'scripts/gitops-fixture.py', 'start', '--source', str(self.repo)], 'fixture-start', 900)
        self.run(['bash', 'scripts/bootstrap-argocd.sh', 'activate', '--repo-url', OBSERVE.CLUSTER_REPO, '--image-mode', 'published',
                  '--image-pull-secret', LIVE.SECRET_NAME, '--output', str(self.output / 'bootstrap-activate')], 'published-activate')
        self.runner = OBSERVE.Runner(self.output)
        self.runner.fixture = json.loads((BOOT.STATE / 'fixture.json').read_text());self.runner.repo = self.repo
        self.runner.ownership();self.runner.check_origin()
        credentials = json.loads((BOOT.LOCAL.STATE / 'credentials.json').read_text())
        self.env.update({key: credentials[key] for key in ('DEMO_PASSWORD', 'AUTH_SIGNING_KEY')})
        nodes = self.runner.get('nodes', namespace='default')['items']
        self.meta['nodes'] = [{'name': n['metadata']['name'], 'capacity': n['status']['capacity'], 'nodeInfo':
                               {k: n['status']['nodeInfo'].get(k) for k in ('architecture', 'kubeletVersion', 'containerRuntimeVersion')}} for n in nodes]
        self.wait_apps('baseline', idle=True)
        self.install_monitoring()
        return self

    def observe(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        return VERIFY.observe(self.runner, directory, OBSERVE.CLUSTER_REPO)

    def validate_snapshot(self, state):
        return VERIFY.validate_snapshot(*state, self.images, self.revision, OBSERVE.CLUSTER_REPO)

    def wait_apps(self, label, idle=False, timeout=480):
        directory = self.output / label;directory.mkdir(parents=True, exist_ok=True)
        start = time.monotonic()
        while True:
            try:
                state = self.observe(directory)
                self.validate_snapshot(state)
                if idle:
                    deployments = {d['metadata']['name']: d for d in state[1]}
                    require(all(deployments[name]['spec']['replicas'] == minimum for name, minimum in SCALING.MINIMA.items()), 'Waiting for HPA minima')
                    apps = {a['metadata']['name']: a for a in state[0]}
                    hpas = SCALING.list_items(self.runner, 'hpa')
                    require({h['metadata']['name'] for h in hpas} == set(SCALING.MINIMA), 'Waiting for both HPAs')
                    rows = [SCALING.project_hpa(h, deployments[h['metadata']['name']], apps['helmsman-' + h['metadata']['name']]) for h in hpas]
                    require(all(h['metricsValid'] and h['replicaIgnored'] and h['fullyReady'] and h['cpuUtilization'] <= 60 and
                                h['currentReplicas'] == h['desiredReplicas'] == SCALING.MINIMA[h['name']] for h in rows), 'Waiting for valid, stable idle CPU and HPA counts')
                    self.last_idle_hpas = rows;self.write(label + '/idle-hpas.json', rows)
                return state
            except (OBSERVE.GitOpsError, KeyError) as error:
                require(time.monotonic() - start < timeout, label + ' timed out: ' + self.safe(error));time.sleep(3)

    def install_monitoring(self):
        require(not self.runner.get('namespace', NAMESPACE, namespace='default'), 'Monitoring namespace already exists')
        storage = self.runner.get('storageclasses', namespace='default')
        require(any(s['metadata']['name'] == 'standard' and s['provisioner'] == 'rancher.io/local-path' for s in storage['items']),
                'This local profile requires kind standard local-path storage')
        BOOT.ensure_namespace(ROOT / 'deploy/platform/monitoring/namespace.yaml', self.owner)
        namespace = self.runner.get('namespace', NAMESPACE, namespace='default')
        labels = namespace['metadata']['labels']
        require(labels.get('helmsman.dev/local-owner') == self.owner['runId'] and
                labels.get('pod-security.kubernetes.io/enforce') == 'restricted' and
                labels.get('pod-security.kubernetes.io/enforce-version') == 'v1.36', 'Monitoring namespace policy/ownership mismatch')
        self.write('monitoring-namespace.json', {'name': NAMESPACE, 'labels': labels})
        secret = {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': 'grafana-admin', 'namespace': NAMESPACE},
                  'type': 'Opaque', 'stringData': {'password': self.password}}
        BOOT.LOCAL.kube('create', '-f', '-', data=json.dumps(secret), private=True)
        documents = BOOT.yaml_documents(ROOT / 'deploy/platform/monitoring/argocd.yaml')
        for document in documents:
            require(document['metadata']['name'] == 'helmsman-monitoring' and document['metadata']['namespace'] == 'argocd', 'Unexpected platform bootstrap scope')
            if document['kind'] == 'AppProject':document['spec']['sourceRepos'] = [OBSERVE.CLUSTER_REPO]
            elif document['kind'] == 'Application':document['spec']['source']['repoURL'] = OBSERVE.CLUSTER_REPO
            else:require(False, 'Unexpected platform bootstrap resource')
        manifest = {'apiVersion': 'v1', 'kind': 'List', 'items': documents}
        self.write('monitoring-bootstrap-manifests.json', manifest)
        text = BOOT.LOCAL.kube('apply', '-f', '-', data=json.dumps(manifest))
        (self.output / 'monitoring-bootstrap.txt').write_text(self.safe(text))
        self.wait_platform()
        for name, port, local in [('prometheus', 9090, 9091), ('grafana', 3000, 3001)]:
            log = (self.output / ('port-forward-' + name + '.txt')).open('w')
            process = subprocess.Popen(['kubectl', '--context', 'kind-helmsman', '-n', NAMESPACE, 'port-forward',
                       'service/' + name, str(local) + ':' + str(port), '--address', '127.0.0.1'], cwd=ROOT, env=self.env,
                       stdout=log, stderr=subprocess.STDOUT, text=True)
            self.forwards.append((process, log))
        self.poll(lambda: self.http(self.prom_url + '/-/ready', raw=True), 'Prometheus port-forward')
        self.poll(lambda: self.http(self.grafana_url + '/api/health'), 'Grafana health')

    def platform_status(self):
        app = self.runner.get('application.argoproj.io', 'helmsman-monitoring', namespace='argocd') or {}
        status = app.get('status') or {}
        record = {'at': BOOT.now(), 'sync': status.get('sync', {}).get('status'), 'revision': status.get('sync', {}).get('revision'),
                  'health': status.get('health', {}).get('status')}
        with (self.output / 'monitoring-application.jsonl').open('a') as f:f.write(json.dumps(record) + '\n')
        require(record['sync'] == 'Synced' and record['health'] == 'Healthy' and record['revision'] == self.revision,
                'Monitoring Application is not healthy on the intended revision')
        return record

    def wait_platform(self):
        return self.poll(self.platform_status, 'monitoring Git reconciliation', timeout=600)

    def poll(self, action, label, timeout=180):
        start = time.monotonic()
        while True:
            try:return action()
            except (OSError, ValueError, RuntimeError, KeyError) as error:
                require(time.monotonic() - start < timeout, label + ' timed out: ' + self.safe(error));time.sleep(3)

    def http(self, url, *, data=None, raw=False, grafana=False):
        headers = {'Content-Type': 'application/json'}
        if grafana:headers['Authorization'] = 'Basic ' + base64.b64encode(('admin:' + self.password).encode()).decode()
        request = Request(url, data=json.dumps(data).encode() if data is not None else None, headers=headers)
        with urlopen(request, timeout=30) as response:
            body = response.read(16 * 1024 * 1024)
            require(response.status == 200, 'Unexpected HTTP monitoring status')
        return body.decode() if raw else json.loads(body)

    def query(self, expression, at=None):
        from urllib.parse import urlencode
        parameters = {'query': expression}
        if at is not None:parameters['time'] = str(at)
        data = self.http(self.prom_url + '/api/v1/query?' + urlencode(parameters))
        require(data.get('status') == 'success', 'Prometheus query failed')
        return data['data']['result']

    def commit(self, message, paths):
        self.revision, _ = self.runner.commit_push(message, [Path(p) for p in paths])
        self.images = VERIFY.expected_images(self.repo, self.revision, 'amd64')
        return self.revision

    def reload(self):
        # Reload current Git-projected files without replacing TSDB/alert state.
        self.http(self.prom_url + '/-/reload', data={}, raw=True)

    def failure_diagnostics(self):
        # Project only diagnostic fields: never export pod specs, environment
        # variables or Secrets. kubectl logs --all-pods is supported by the
        # pinned kubectl; both current and previous containers remain bounded.
        pod_columns = ('custom-columns=NAME:.metadata.name,PHASE:.status.phase,DELETING:.metadata.deletionTimestamp,'
                       'READY:.status.containerStatuses[*].ready,RESTARTS:.status.containerStatuses[*].restartCount,'
                       'WAITING:.status.containerStatuses[*].state.waiting.reason,'
                       'LASTTERMINATION:.status.containerStatuses[*].lastState.terminated.reason')
        deployment_columns = ('custom-columns=NAME:.metadata.name,GENERATION:.metadata.generation,'
                              'OBSERVED:.status.observedGeneration,DESIRED:.spec.replicas,'
                              'UPDATED:.status.updatedReplicas,READY:.status.readyReplicas,AVAILABLE:.status.availableReplicas')
        service_columns = ('custom-columns=NAME:.metadata.name,TYPE:.spec.type,CLUSTERIP:.spec.clusterIP,'
                           'SELECTOR:.spec.selector,PORT:.spec.ports[*].port,TARGETPORT:.spec.ports[*].targetPort,'
                           'NODEPORT:.spec.ports[*].nodePort')
        endpoint_columns = ('custom-columns=NAME:.metadata.name,ADDRESSES:.endpoints[*].addresses,'
                            'READY:.endpoints[*].conditions.ready,SERVING:.endpoints[*].conditions.serving,'
                            'TERMINATING:.endpoints[*].conditions.terminating,TARGETPOD:.endpoints[*].targetRef.name,PORT:.ports[*].port')
        commands = [('helmsman-platform', 'traefik-deployment', ['get', 'deployment/traefik', '-o', deployment_columns]),
                    ('helmsman-platform', 'traefik-pods', ['get', 'pods', '-l', 'app.kubernetes.io/name=traefik', '-o', pod_columns]),
                    ('helmsman-platform', 'traefik-current', ['logs', 'deployment/traefik', '--all-pods=true', '--all-containers=true', '--tail=80', '--timestamps=true']),
                    ('helmsman-platform', 'traefik-previous', ['logs', 'deployment/traefik', '--all-pods=true', '--all-containers=true', '--tail=80', '--timestamps=true', '--previous=true']),
                    ('helmsman-platform', 'traefik-events', ['get', 'events', '-o', 'custom-columns=REASON:.reason,MESSAGE:.message'])]
        for namespace, name in [('helmsman-platform', 'traefik'), ('helmsman', 'gateway')]:
            commands.extend([(namespace, name + '-service', ['get', 'service/' + name, '-o', service_columns]),
                             (namespace, name + '-endpointslices', ['get', 'endpointslices', '-l', 'kubernetes.io/service-name=' + name, '-o', endpoint_columns])])
        commands.extend([(NAMESPACE, 'pods', ['get', 'pods', '-o', pod_columns]),
                         (NAMESPACE, 'events', ['get', 'events', '-o', 'custom-columns=REASON:.reason,MESSAGE:.message'])])
        commands.extend((NAMESPACE, name, ['logs', 'deployment/' + name, '--tail=80', '--timestamps=true'])
                        for name in ('prometheus', 'grafana', 'kube-state-metrics'))
        for index, (namespace, label, args) in enumerate(commands, 1):
            # Use bounded identity queries here: the normal ownership helper's
            # general-purpose Docker timeout is too long for failure diagnostics.
            engine = self.run(['docker', 'info', '--format', '{{.ID}}'], 'diagnostic-owner-' + str(index) + '-engine', 5)
            require(engine == self.owner['engineId'], 'Diagnostic engine ownership changed')
            node = self.run(['docker', 'inspect', '--format', '{{.Id}}', 'helmsman-control-plane'],
                            'diagnostic-owner-' + str(index) + '-node', 5)
            require(node == self.owner['nodeId'], 'Diagnostic cluster ownership changed')
            try:
                self.run(['kubectl', '--kubeconfig', self.env['KUBECONFIG'], '--context', 'kind-helmsman',
                          '--request-timeout=4s', '-n', namespace, *args], 'diagnostic-' + label, 5)
            except Exception as diagnostic:
                self.meta.setdefault('diagnosticFailures', []).append({'name': label, 'errorType': type(diagnostic).__name__})

    def finish(self, error=None):
        if error:
            self.meta['error'] = self.safe(error)
            self.meta['errorFrames'] = [{'file': Path(f.filename).name, 'line': f.lineno, 'function': f.name}
                                        for f in traceback.extract_tb(error.__traceback__)]
            if hasattr(self, 'owner'):
                try:
                    self.failure_diagnostics()
                except Exception as diagnostic:self.meta['diagnosticError'] = self.safe(diagnostic)
        for process, log in reversed(self.forwards):
            process.terminate()
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
            log.close()
        self.meta['completedAt'] = BOOT.now()
        self.write('commands.json', self.commands);self.write('result.json', self.meta)
