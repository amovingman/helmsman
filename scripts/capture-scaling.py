#!/usr/bin/env python3
"""Measure Git-owned gateway/orders CPU autoscaling under real business traffic.

Fresh native AMD64 CI only. Git enables the HPA profile and changes a harmless
gateway timeout while scaled. Private immutable images are read, never published.
CPU/HPA/pod histories, every failure and owned cleanup are retained by the job.
"""
import argparse
import base64
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
import traceback
import uuid

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('scaling_live', ROOT / 'scripts/check-live-rollback.py')
LIVE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LIVE)
BOOT, OBSERVE, UPDATE, VERIFY = LIVE.BOOT, LIVE.OBSERVE, LIVE.UPDATE, LIVE.VERIFY
ROLLOUT = VERIFY.DEPLOY.module('scaling_rollout_summary', 'test-rollout.py')
SIX = VERIFY.DEPLOY.module('scaling_cpu_quantities', 'verify-cluster.py')
require = OBSERVE.require
MINIMA = {'gateway': 2, 'orders': 1}
RATE, WARMUP, RAMP, HOLD, RECOVERY = 300, 30, 60, 180, 180
SECRET_NAME = 'helmsman-ghcr-pull'


def list_items(runner, resource, **kwargs):
    # kubectl --ignore-not-found can produce no body before Argo creates the
    # first resource. An empty collection is pending, not a malformed snapshot.
    value = runner.get(resource, **kwargs)
    require(value is None or isinstance(value, dict), 'Expected a Kubernetes resource list')
    items = (value or {}).get('items', [])
    require(isinstance(items, list), 'Expected Kubernetes list items')
    return items


def analyze_history(history, reconciliation_sha):
    result = {}
    for name, minimum in MINIMA.items():
        rows = [(sample, next((h for h in sample['hpas'] if h['name'] == name), {})) for sample in history]
        baseline = [h for sample, h in rows if sample['phase'] == 'baseline' and h.get('metricsValid') and
                    h.get('deploymentReplicas') == minimum and h.get('readyReplicas') == minimum and h.get('fullyReady')]
        scaled = [(sample, h) for sample, h in rows if sample['phase'] == 'hold' and h.get('metricsValid') and
                  h.get('readyReplicas', 0) > minimum and h.get('fullyReady') and h.get('desiredReplicas', 0) > minimum]
        reconciled = [(s, h) for s, h in scaled if s['appsReady'] and s['gitSha'] == reconciliation_sha and h.get('replicaIgnored')]
        recovered = [h for sample, h in rows if sample['phase'] == 'recovery' and h.get('metricsValid') and
                     h.get('deploymentReplicas') == h.get('desiredReplicas') == h.get('readyReplicas') == minimum and h.get('fullyReady')]
        demand = any(h.get('metricsValid') and isinstance(h.get('cpuUtilization'), int) and h['cpuUtilization'] > h['targetCPU']
                     for s, h in rows if s['phase'] in {'ramp', 'hold'})
        rescale = any(e.get('service') == name and e.get('reason') == 'SuccessfulRescale' and e.get('duringLoad') and
                      (e.get('newReplicas') or 0) > minimum for s in history if s['phase'] in {'ramp', 'hold'} for e in s.get('events', []))
        require(baseline and scaled and reconciled and recovered and demand and rescale,
                'Missing valid CPU, ready scale-out, Git reconciliation, controller event or recovery evidence: ' + name)
        resets = 0
        for sample, h in rows:
            suspicious = (sample['phase'] == 'hold' and sample['gitSha'] == reconciliation_sha and
                          h.get('desiredReplicas', 0) > minimum and h.get('deploymentReplicas', minimum) <= minimum and
                          h.get('metricsValid') and isinstance(h.get('cpuUtilization'), int) and
                          h['cpuUtilization'] > h.get('targetCPU', 60))
            resets = resets + 1 if suspicious else 0
            require(resets < 2, 'Repeated replica reset during CPU demand: ' + name)
        result[name] = {'minReplicas': minimum, 'peakReadyReplicas': max(h.get('readyReplicas', 0) for _, h in rows),
                        'peakDesiredReplicas': max(h.get('desiredReplicas', 0) for _, h in rows),
                        'scaledAt': scaled[0][0]['at'], 'gitReconciledWhileScaledAt': reconciled[0][0]['at'], 'recovered': True}
    return result


def project_hpa(hpa, deployment, app):
    name = hpa['metadata']['name'];spec = hpa['spec'];status = hpa.get('status') or {}
    # Newly created HPAs serialize currentMetrics as null until the controller
    # receives its first resource sample. Preserve that as metricsValid=False.
    cpu = next((m.get('resource', {}) for m in (status.get('currentMetrics') or []) if m.get('type') == 'Resource' and m.get('resource', {}).get('name') == 'cpu'), {})
    utilization = cpu.get('current', {}).get('averageUtilization')
    target = spec['metrics'][0]['resource']['target']['averageUtilization']
    conditions = {c['type']: c['status'] for c in (status.get('conditions') or [])}
    ignore = app.get('spec', {}).get('ignoreDifferences') or []
    ignored = {'group': 'apps', 'kind': 'Deployment', 'name': name, 'namespace': 'helmsman', 'jsonPointers': ['/spec/replicas']} in ignore
    ignored = ignored and 'RespectIgnoreDifferences=true' in (app.get('spec', {}).get('syncPolicy', {}).get('syncOptions') or [])
    requests = deployment['spec']['template']['spec']['containers'][0]['resources']['requests']['cpu']
    require(SIX.quantity(requests) == SIX.quantity('20m'), 'Unexpected measured CPU request: ' + name)
    require(spec['minReplicas'] == MINIMA[name] and spec['maxReplicas'] == 4 and target == 60 and
            spec['scaleTargetRef'] == {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'name': name}, 'Unexpected HPA target/bounds: ' + name)
    return {'name': name, 'min': spec['minReplicas'], 'max': spec['maxReplicas'], 'targetCPU': target,
            'cpuUtilization': utilization, 'cpuRequest': requests, 'currentReplicas': status.get('currentReplicas', 0),
            'desiredReplicas': status.get('desiredReplicas', 0), 'deploymentReplicas': deployment['spec'].get('replicas', 1),
            'readyReplicas': deployment.get('status', {}).get('readyReplicas', 0),
            'fullyReady': OBSERVE.deployment_ready(deployment), 'replicaIgnored': ignored,
            'metricsValid': isinstance(utilization, int) and utilization >= 0 and conditions.get('ScalingActive') == 'True',
            'conditions': conditions, 'behavior': spec.get('behavior')}


def recovered_snapshot(record, state, images, revision):
    if not all(h['fullyReady'] and h['metricsValid'] and h['deploymentReplicas'] == h['desiredReplicas'] == MINIMA[h['name']] for h in record['hpas']):
        return False
    try:
        VERIFY.validate_snapshot(*state, images, revision, OBSERVE.CLUSTER_REPO)
        return True
    except OBSERVE.GitOpsError:
        # Wait for predecessors to finish draining before write-path checks.
        return False


def scaling_summary(data):
    expected = 20 * WARMUP + (20 + RATE) * RAMP / 2 + RATE * HOLD + RATE / 2
    count = data['metrics']['business_requests']['values']['count']
    require(isinstance(count, (int, float)) and int(count) == count and abs(count - expected) <= 2,
            'Completed business samples do not match the declared arrival schedule')
    duration = data.get('state', {}).get('testRunDurationMs', 0)
    active = WARMUP + RAMP + HOLD + 1
    require(isinstance(duration, (int, float)) and duration >= active * 1000 - 250,
            'k6 exited before completing the declared business schedule')
    # A zero-rate trailing stage schedules nothing and k6 can finish there.
    # The observer below owns the full, separately measured recovery window.
    result = ROLLOUT.validate_summary(data, expected=int(count))
    result.update(k6TestRunDurationMs=duration, plannedBusinessSamples=expected)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args();output = UPDATE.fresh_output(args.output)
    environment = dict(os.environ)
    environment['PATH'] = str(ROOT / '.tools/platform/bin') + os.pathsep + environment.get('PATH', '')
    environment['KUBECONFIG'] = str(BOOT.LOCAL.KUBECONFIG)
    os.environ.update(PATH=environment['PATH'], KUBECONFIG=environment['KUBECONFIG'])
    result = {'schemaVersion': 1, 'status': 'failed', 'startedAt': BOOT.now(),
              'scope': 'Native business-read CPU autoscaling, Git reconciliation while scaled and recovery; no capacity/availability SLO'}
    commands, history, process = [], [], None
    console = None

    def run(command, label, timeout=180):
        entry = {'command': command, 'startedAt': BOOT.now()};commands.append(entry)
        try:
            completed = subprocess.run(command, cwd=ROOT, env=environment, capture_output=True, text=True, timeout=timeout)
            text = completed.stdout + completed.stderr;entry.update(exitCode=completed.returncode)
        except subprocess.TimeoutExpired as error:
            def captured(v):
                return v.decode(errors='replace') if isinstance(v, bytes) else (v or '')
            text = captured(error.stdout) + captured(error.stderr);entry.update(exitCode=None, timedOut=True)
        entry['completedAt'] = BOOT.now()
        for key in ('GHCR_TOKEN', 'DEMO_PASSWORD', 'AUTH_SIGNING_KEY'):
            if environment.get(key):text = text.replace(environment[key], '[REDACTED]')
        (output / (label + '.txt')).write_text(OBSERVE.safe_text(text))
        require(entry.get('exitCode') == 0 and not entry.get('timedOut'), label + ' failed; see safe output')
        return completed.stdout.strip()

    try:
        require(environment.get('GITHUB_REF') in {'refs/heads/main', 'refs/heads/codex/autoscaling-gate'}, 'Use trusted main or autoscaling review branch')
        LIVE.validate_context(dict(environment, GITHUB_REF='refs/heads/main'), platform.machine())
        require(not (BOOT.LOCAL.STATE / 'owner.json').exists() and not (BOOT.STATE / 'fixture.json').exists(), 'Fresh runner required; preserve existing ownership')
        require(run(['docker', 'info', '--format', '{{.Architecture}}'], 'engine-architecture') in {'x86_64', 'amd64'}, 'Native AMD64 engine required')
        checkout = run(['git', 'rev-parse', 'HEAD'], 'checkout-sha')
        require(not run(['git', 'status', '--porcelain'], 'checkout-status'), 'CI checkout must be clean')
        require(run(['git', 'rev-parse', '--is-shallow-repository'], 'history') == 'false', 'Full history required')
        images = VERIFY.expected_images(ROOT, checkout, 'amd64')
        OBSERVE.write_json(output / 'images.json', images)
        result.update(checkoutGitSha=checkout, images=images,
                      generator={'placement': 'same native host as kind', 'architecture': platform.machine(), 'logicalCPUs': os.cpu_count(),
                                 'memoryBytes': os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')},
                      workload={'endpoint': '/api/orders/order-demo', 'warmupSeconds': WARMUP, 'rampSeconds': RAMP,
                                'holdSeconds': HOLD, 'recoverySeconds': RECOVERY, 'peakScheduledReadsPerSecond': RATE,
                                'scriptSha256': __import__('hashlib').sha256((ROOT / 'tests/k6/scaling.js').read_bytes()).hexdigest()})
        for label, command in [('git', ['git', '--version']), ('kind', ['kind', 'version']), ('k6', ['k6', 'version']),
                               ('kubectl', ['kubectl', 'version', '--client', '-o', 'json']), ('helm', ['helm', 'version', '--short'])]:
            run(command, 'version-' + label)
        print('bootstrap: creating fresh owned native cluster', flush=True)
        run(['bash', 'scripts/local-cluster.sh', 'up'], 'local-bootstrap', 1500)
        owner = BOOT.LOCAL.owned_cluster();BOOT.require_application_namespace(owner)
        require(not BOOT.LOCAL.kube('get', 'secret', SECRET_NAME, '-n', 'helmsman', '--ignore-not-found', '-o', 'name').strip(), 'Pull Secret already exists')
        auth = base64.b64encode((environment['GHCR_USERNAME'] + ':' + environment['GHCR_TOKEN']).encode()).decode()
        secret = {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': SECRET_NAME, 'namespace': 'helmsman',
                  'labels': {'helmsman.dev/local-owner': owner['runId']}}, 'type': 'kubernetes.io/dockerconfigjson',
                  'stringData': {'.dockerconfigjson': json.dumps({'auths': {'ghcr.io': {'auth': auth}}})}}
        BOOT.LOCAL.kube('create', '-f', '-', data=json.dumps(secret), private=True)
        run(['bash', 'scripts/bootstrap-argocd.sh', 'install', '--output', str(output / 'bootstrap-install')], 'argocd-install', 900)
        source = BOOT.STATE / ('source-autoscaling-' + uuid.uuid4().hex)
        run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--no-local', '--', str(ROOT), str(source)], 'source-clone')
        run(['git', '-C', str(source), 'checkout', '-B', 'main', checkout], 'source-main')
        values = source / 'deploy/argocd/apps/values.yaml'
        content = values.read_text();require(content.count('autoscalingEnabled: false') == 1, 'Expected fixed baseline profile')
        values.write_text(content.replace('autoscalingEnabled: false', 'autoscalingEnabled: true'))
        for command in [['add', 'deploy/argocd/apps/values.yaml'], ['-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false',
                        '-c', 'user.name=Helmsman Scaling Test', '-c', 'user.email=scaling@example.invalid', 'commit', '-m', 'test: enable Git-owned HPA profile']]:
            run(['git', '-C', str(source), *command], 'profile-' + ('add' if command[0] == 'add' else 'commit'))
        baseline = run(['git', '-C', str(source), 'rev-parse', 'HEAD'], 'profile-sha')
        result['profileGitSha'] = baseline
        run(['python3', 'scripts/gitops-fixture.py', 'start', '--source', str(source)], 'fixture-start', 900)
        run(['bash', 'scripts/bootstrap-argocd.sh', 'activate', '--repo-url', OBSERVE.CLUSTER_REPO, '--image-mode', 'published',
             '--image-pull-secret', SECRET_NAME, '--output', str(output / 'bootstrap-activate')], 'published-activate')
        runner = OBSERVE.Runner(output);runner.fixture = json.loads((BOOT.STATE / 'fixture.json').read_text());runner.repo = source
        runner.ownership();runner.check_origin()
        credentials = json.loads((BOOT.LOCAL.STATE / 'credentials.json').read_text())
        environment.update({k: credentials[k] for k in ('DEMO_PASSWORD', 'AUTH_SIGNING_KEY')})
        nodes = runner.get('nodes', namespace='default')['items']
        result['nodes'] = [{'name': n['metadata']['name'], 'capacity': n['status']['capacity'], 'nodeInfo':
                            {k: n['status']['nodeInfo'].get(k) for k in ('architecture', 'kubeletVersion', 'containerRuntimeVersion')}} for n in nodes]
        desired_sha = baseline
        load_started_at = None
        observations = output / 'history';observations.mkdir()

        def sample(phase, elapsed=0):
            apps, deployments, pods = VERIFY.observe(runner, observations, OBSERVE.CLUSTER_REPO)
            hpas = list_items(runner, 'hpa')
            require({h['metadata']['name'] for h in hpas} == set(MINIMA), 'Expected exactly gateway/orders HPAs')
            metrics = list_items(runner, 'pods.metrics.k8s.io')
            dp = {d['metadata']['name']: d for d in deployments};app = {a['metadata']['name']: a for a in apps}
            events = list_items(runner, 'events')
            projected = []
            for e in events:
                if e.get('involvedObject', {}).get('kind') != 'HorizontalPodAutoscaler' or e['involvedObject']['name'] not in MINIMA:continue
                message = OBSERVE.safe_text(e.get('message', ''))[:1000]
                size = re.search(r'New size:\s*([0-9]+)', message)
                at = e.get('lastTimestamp') or e.get('eventTime') or e.get('firstTimestamp') or e['metadata'].get('creationTimestamp')
                during = bool(load_started_at and at and datetime.fromisoformat(at.replace('Z', '+00:00')) >= load_started_at)
                projected.append({'service': e['involvedObject']['name'], 'reason': e.get('reason'), 'message': message,
                                  'uid': e['metadata'].get('uid'), 'count': e.get('count'), 'lastTimestamp': at,
                                  'newReplicas': int(size[1]) if size else None, 'duringLoad': during})
            record = {'at': BOOT.now(), 'elapsedSeconds': round(elapsed, 3), 'phase': phase, 'gitSha': desired_sha,
                      'appsReady': OBSERVE.apps_ready(apps, desired_sha, OBSERVE.CLUSTER_REPO),
                      'hpas': [project_hpa(h, dp[h['metadata']['name']], app['helmsman-' + h['metadata']['name']]) for h in hpas],
                      'podCPU': [{'pod': m['metadata']['name'], 'containers': [{'name': c['name'], 'cpu': c['usage']['cpu'],
                                  'memory': c['usage']['memory']} for c in m['containers']]} for m in metrics], 'events': projected,
                      'generatorHostLoadAverage': list(os.getloadavg())}
            history.append(record)
            with (output / 'scaling-history.jsonl').open('a') as f:f.write(json.dumps(record) + '\n')
            return record, (apps, deployments, pods)

        print('baseline: waiting for exact Git revision, valid CPU metrics and HPA minima', flush=True)
        started = time.monotonic()
        while True:
            try:
                record, state = sample('baseline')
                VERIFY.validate_snapshot(*state, images, baseline, OBSERVE.CLUSTER_REPO)
                require(all(h['metricsValid'] and h['replicaIgnored'] and h['fullyReady'] and h['deploymentReplicas'] == MINIMA[h['name']] for h in record['hpas']), 'HPAs/CPU baseline not ready')
                break
            except (OBSERVE.GitOpsError, KeyError) as error:
                require(time.monotonic() - started < 480, 'Baseline timed out: ' + str(error));time.sleep(5)
        run(['python3', 'scripts/verify-cluster.py', '--output', str(output / 'baseline-functional')], 'baseline-business', 300)
        summary = output / 'k6-summary.json'
        command = ['k6', 'run', '--env', 'BASE_URL=http://127.0.0.1:8088', '--env', 'INGRESS_HOST=helmsman.local',
                   '--env', 'SUMMARY_PATH=' + str(summary), '--env', 'REQUEST_RATE=' + str(RATE),
                   '--env', 'WARMUP_SECONDS=' + str(WARMUP), '--env', 'RAMP_SECONDS=' + str(RAMP),
                   '--env', 'HOLD_SECONDS=' + str(HOLD), '--env', 'RECOVERY_SECONDS=' + str(RECOVERY), 'tests/k6/scaling.js']
        commands.append({'command': command, 'startedAt': BOOT.now()})
        console = (output / 'k6-console.txt').open('w')
        process = subprocess.Popen(command, cwd=ROOT, env=environment, stdout=console, stderr=subprocess.STDOUT, text=True)
        load_started = time.monotonic();load_started_at = datetime.fromisoformat(BOOT.now());reconciliation = None
        print('load: warm-up, ramp, hold and zero-rate recovery; observing both HPAs', flush=True)
        while process.poll() is None:
            elapsed = time.monotonic() - load_started
            require(elapsed < WARMUP + RAMP + HOLD + RECOVERY + 90, 'Load process exceeded its bounded schedule')
            phase = 'warmup' if elapsed < WARMUP else 'ramp' if elapsed < WARMUP + RAMP else 'hold' if elapsed < WARMUP + RAMP + HOLD + 1 else 'recovery'
            record, _ = sample(phase, elapsed)
            if reconciliation is None and phase == 'hold' and all(h['metricsValid'] and h['fullyReady'] and h['readyReplicas'] > MINIMA[h['name']] for h in record['hpas']):
                runner.ownership();runner.check_origin()
                values.write_text(OBSERVE.timeout_values(values.read_text(), '6s'))
                desired_sha, _ = runner.commit_push('test: reconcile Git configuration while HPA owns replicas', [Path('deploy/argocd/apps/values.yaml')])
                reconciliation = desired_sha
                result['reconciliationGitSha'] = reconciliation
                print('Git configuration committed while both services are scaled: ' + reconciliation, flush=True)
            time.sleep(5)
        commands[-1].update(exitCode=process.returncode, completedAt=BOOT.now())
        console.close();console = None
        require(process.returncode == 0 and summary.is_file(), 'k6 failed; preserve summary and console')
        data = json.loads(summary.read_text())
        result['businessSummary'] = scaling_summary(data)
        require(reconciliation is not None, 'Both services never became ready above their minima under business traffic')
        recovery_started = time.monotonic()
        result['recoveryStartedAt'] = BOOT.now()
        while True:
            record, state = sample('recovery', time.monotonic() - load_started)
            if recovered_snapshot(record, state, images, reconciliation) and time.monotonic() - recovery_started >= RECOVERY:break
            require(time.monotonic() - recovery_started < RECOVERY + 120, 'HPAs did not recover to minima');time.sleep(5)
        result['observedRecoverySeconds'] = round(time.monotonic() - recovery_started, 3)
        VERIFY.validate_snapshot(*state, images, reconciliation, OBSERVE.CLUSTER_REPO)
        result['scaling'] = analyze_history(history, reconciliation)
        run(['python3', 'scripts/verify-cluster.py', '--output', str(output / 'recovered-functional')], 'recovered-business', 300)
        require(run(['git', 'rev-parse', 'HEAD'], 'final-sha') == checkout and not run(['git', 'status', '--porcelain'], 'final-status'), 'Source checkout changed')
        result.update(status='passed', completedSamples=len(history))
    except Exception as error:
        result['error'] = OBSERVE.safe_text(error)
        result['errorFrames'] = [{'file': Path(frame.filename).name, 'line': frame.lineno, 'function': frame.name}
                                 for frame in traceback.extract_tb(error.__traceback__)]
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:process.wait(timeout=15)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=10)
        if console is not None:console.close()
        result['completedAt'] = BOOT.now()
        OBSERVE.write_json(output / 'commands.json', commands)
        OBSERVE.write_json(output / 'result.json', result)
    require(result['status'] == 'passed', result.get('error', 'Scaling gate failed'))
    print('PASS: valid CPU, ready scale-out, Git ownership and recovery for both HPAs')


if __name__ == '__main__':
    try:main()
    except (OSError, ValueError, RuntimeError) as error:
        print('FAIL: ' + OBSERVE.safe_text(error), file=sys.stderr);sys.exit(1)
