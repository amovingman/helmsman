#!/usr/bin/env python3
"""Rehearse ingress recovery against the retained, owned local kind cluster.

Only a temporary loopback proxy injects faults. Kubernetes configuration is
read-only; the one final strict functional suite performs its normal fixture
writes. This is not the native AMD64 monitoring/capacity replay.
"""
import argparse
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import threading
import time
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / filename)
    result = importlib.util.module_from_spec(spec);spec.loader.exec_module(result)
    return result


RECOVERY = module('local_recovery_probe', 'check-ingress-recovery.py')
LOCAL = module('local_recovery_owner', 'local-cluster.py')
VERIFY = module('local_recovery_functional', 'verify-cluster.py')
TRAFFIC = module('local_recovery_traffic', 'test-rollout.py')


def now():return datetime.now(timezone.utc).isoformat()


class Context:
    def __init__(self, output, environment):
        self.output, self.env, self.runner = output, environment, self

    def command(self, command, timeout=30):
        result = subprocess.run(command, cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=timeout)
        if result.returncode:raise RuntimeError('Local command failed: ' + Path(command[0]).name)
        return result.stdout

    def write(self, name, data):
        path = self.output / name;path.parent.mkdir(parents=True, exist_ok=True)
        VERIFY.write_json(path, data, [self.env.get(k) for k in ('DEMO_PASSWORD', 'AUTH_SIGNING_KEY')])


class FaultProxy(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(('127.0.0.1', 0), ProxyHandler)
        self.lock, self.stop = threading.Lock(), threading.Event()
        self.mode, self.remaining, self.events = 'healthy', 0, []
        self.thread = threading.Thread(target=self.serve_forever, daemon=True);self.thread.start()

    def configure(self, mode, count=1):
        with self.lock:self.mode, self.remaining = mode, count

    def event(self, path):
        with self.lock:
            mode = self.mode if self.remaining != 0 else 'healthy'
            if self.remaining > 0:self.remaining -= 1
            self.events.append({'at': now(), 'path': path, 'mode': mode})
            return mode

    def close(self):
        self.stop.set()
        try:self.shutdown()
        finally:self.server_close();self.thread.join(timeout=3)
        if self.thread.is_alive():raise RuntimeError('Fault proxy did not stop')


class ProxyHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):pass

    def do_POST(self):self.exchange()
    def do_GET(self):self.exchange()

    def exchange(self):
        if (self.command, self.path) not in {('POST', '/api/login'), ('GET', '/api/orders/order-demo')}:
            self.send_error(404);return
        mode = self.server.event(self.path)
        if mode == 'stall':
            self.server.stop.wait(9)
            self.close_connection = True
            return
        if mode == 'unavailable':
            self.send_response(503);self.send_header('Content-Length', '0');self.end_headers();return
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 <= length <= 8192:self.send_error(413);return
        body = self.rfile.read(length) if length else None
        headers = {k: self.headers[k] for k in ('Content-Type', 'Authorization', 'X-Request-ID') if k in self.headers}
        headers['Host'] = 'helmsman.local'
        connection = HTTPConnection('127.0.0.1', 8088, timeout=7)
        try:
            connection.request(self.command, self.path, body=body, headers=headers)
            response = connection.getresponse();payload = response.read(65537)
            if len(payload) > 65536:raise RuntimeError('Oversized proxy response')
            self.send_response(response.status)
            self.send_header('Content-Length', str(len(payload)))
            if response.getheader('X-Request-ID'):self.send_header('X-Request-ID', response.getheader('X-Request-ID'))
            self.end_headers();self.wfile.write(payload)
        except (OSError, RuntimeError, HTTPException):
            # No request/response bodies, authentication or exception strings.
            self.close_connection = True
        finally:connection.close()


def application_state(ctx, label):
    deployments = json.loads(ctx.command(['kubectl', '--context', 'kind-helmsman', '-n', 'helmsman', 'get', 'deployments', '-o', 'json']))['items']
    if {d['metadata']['name'] for d in deployments} != set(VERIFY.SERVICES):raise RuntimeError('Expected six application Deployments')
    ctx.write(label + '/deployments.json', [VERIFY.deployment_snapshot(d) for d in deployments])
    desired = sorted([{'name': d['metadata']['name'], 'spec': d['spec']} for d in deployments], key=lambda d: d['name'])
    return hashlib.sha256(json.dumps(desired, sort_keys=True).encode()).hexdigest()


def recover(ctx, label, timeout=45, expected='passed'):
    case = Context(ctx.output / label, ctx.env);case.output.mkdir(parents=True)
    try:
        result = RECOVERY.wait_for_ingress(case, timeout)
    except RECOVERY.RecoveryError:
        result = json.loads((case.output / 'ingress-recovery.json').read_text())
    if result['status'] != expected:raise RuntimeError(label + ' did not have expected ' + expected + ' outcome')
    return result


def load_environment(environment, output):
    # Discard inherited k6 configuration, cloud credentials and HTTP proxies.
    value = {k:v for k,v in environment.items() if k in {'PATH','HOME','TMPDIR','LANG','LC_ALL','SYSTEMROOT','DEMO_PASSWORD'}}
    value.update(BASE_URL='http://127.0.0.1:8088', INGRESS_HOST='helmsman.local', REQUEST_RATE='100',
                 DURATION_SECONDS='45', SUMMARY_PATH=str(output / 'load-summary.json'))
    return value


def validate_load(data, exit_code):
    if exit_code != 0:raise RuntimeError('Local traffic failed its thresholds')
    result = TRAFFIC.validate_summary(data, 4500, allow_boundary=True)
    elapsed = data.get('state', {}).get('testRunDurationMs')
    if type(elapsed) not in {int,float} or not math.isfinite(elapsed) or elapsed < 44750:
        raise RuntimeError('Local traffic duration is invalid or ended early')
    return result


def validate_outage(result):
    if result['status'] != 'failed' or not any(not a['success'] and a.get('httpStatus') == 503 and
            a.get('probePhase') == 'login' and a.get('platform', {}).get('ready') for a in result['attempts']):
        raise RuntimeError('Permanent outage did not retain a ready-platform HTTP 503 witness')


def validate_transient(result):
    def timeout_witness(attempt):
        kind = attempt.get('errorType')
        socket_timeout = attempt.get('probePhase') == 'login' and (kind in {'timeout','TimeoutError'} or
                         (kind == 'URLError' and attempt.get('transportReasonType') in {'timeout','TimeoutError'}))
        return not attempt['success'] and attempt.get('platform', {}).get('ready') and (socket_timeout or kind == 'ProbeDeadlineExceeded')
    if result['status'] != 'passed' or not any(timeout_witness(a) for a in result['attempts']):
        raise RuntimeError('Missing ready-pod/header-stall timeout witness')


def finish(ctx, proxy, result):
    try:
        if proxy:
            try:
                proxy.close();result['proxyStopped'] = True
            except Exception as error:
                result.update(status='failed', cleanupErrorType=type(error).__name__, proxyStopped=False)
            finally:
                try:ctx.write('proxy-events.json', proxy.events)
                except Exception as error:result.update(status='failed', evidenceErrorType=type(error).__name__)
    finally:
        result['completedAt'] = now();ctx.write('result.json', result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--docker-context', default='colima-helmsman')
    args = parser.parse_args();output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    environment = dict(os.environ, DOCKER_CONTEXT=args.docker_context, KUBECONFIG=str(LOCAL.KUBECONFIG),
                       PATH=str(ROOT / '.tools/platform/bin') + os.pathsep + os.environ.get('PATH', ''))
    os.environ.update({k: environment[k] for k in ('DOCKER_CONTEXT', 'KUBECONFIG', 'PATH')})
    ctx = Context(output, environment);proxy = None
    result = {'status': 'failed', 'startedAt': now(), 'scope': 'Local retained-cluster recovery rehearsal, not native AMD64 monitoring/capacity replay',
              'awsResourcesCreated': False, 'newHostedVerification': False, 'kubernetesConfigurationMutated': False,
              'phase': 'environment', 'sourceState': 'Working-tree source identified by content hashes',
              'finalBusinessSuiteInvocations': 0, 'nativeAmd64Replay': False, 'originalFailureResolved': False}
    try:
        endpoint = json.loads(ctx.command(['docker', 'context', 'inspect', args.docker_context]))[0]['Endpoints']['docker']['Host']
        if not endpoint.startswith('unix://'):raise RuntimeError('Only an owned local Unix Docker socket is allowed')
        server = ctx.command(['kubectl', 'config', 'view', '--minify', '--context', 'kind-helmsman', '-o', 'jsonpath={.clusters[0].cluster.server}'])
        if urlparse(server).hostname != '127.0.0.1':raise RuntimeError('Kubernetes API must stay on loopback')
        with LOCAL.operation_lock():
            owner = LOCAL.owned_cluster()
            namespace = json.loads(ctx.command(['kubectl', 'get', 'namespace', 'helmsman', '-o', 'json']))
            if namespace['metadata'].get('labels', {}).get('helmsman.dev/local-owner') != owner['runId']:
                raise RuntimeError('Application namespace ownership mismatch')
            credentials = json.loads((LOCAL.STATE / 'credentials.json').read_text())
            environment.update({k: credentials[k] for k in ('DEMO_PASSWORD', 'AUTH_SIGNING_KEY')})
            result.update(checkoutGitSha=ctx.command(['git', 'rev-parse', 'HEAD']).strip(), hostArchitecture=platform.machine(),
                          docker=json.loads(ctx.command(['docker', 'info', '--format', '{"cpus":{{.NCPU}},"memoryBytes":{{.MemTotal}},"architecture":"{{.Architecture}}"}'])),
                          toolVersions={name: ctx.command(command).strip() for name, command in {'kubectl':['kubectl','version','--client','-o','json'], 'k6':['k6','version']}.items()},
                          sourceSha256={p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in
                                        ('scripts/check-local-ingress-recovery.py', 'scripts/check-ingress-recovery.py', 'scripts/verify-cluster.py', 'scripts/test-rollout.py', 'tests/k6/gitops-rollout.js', 'tests/k6/common.js')})
            before = application_state(ctx, 'before')
            result['phase'] = 'baseline';recover(ctx, 'baseline')
            proxy = FaultProxy();RECOVERY.INGRESS_URL = 'http://127.0.0.1:' + str(proxy.server_port)
            result['phase'] = 'single-attempt-control'
            proxy.configure('stall')
            control = VERIFY.Cluster(output / 'single-attempt-control', [credentials['DEMO_PASSWORD']]);control.output.mkdir()
            try:
                control.call(RECOVERY.INGRESS_URL, '/api/login', 200, 'local-control', data={'username':'demo','password':credentials['DEMO_PASSWORD']}, host='helmsman.local')
                raise RuntimeError('Single-attempt negative control unexpectedly passed')
            except VERIFY.CheckError:
                result['singleAttemptControlFailedAsExpected'] = True
            result['phase'] = 'transient-header-stall'
            proxy.configure('stall')
            transient = recover(ctx, 'transient-header-stall')
            validate_transient(transient)
            result['phase'] = 'permanent-503'
            proxy.configure('unavailable', -1)
            validate_outage(recover(ctx, 'permanent-503', timeout=12, expected='failed'))
            RECOVERY.INGRESS_URL = 'http://127.0.0.1:8088'
            result['phase'] = 'bounded-load'
            load_env = load_environment(environment, output)
            load = subprocess.run(['k6', 'run', '--quiet', 'tests/k6/gitops-rollout.js'], cwd=ROOT, env=load_env, text=True, capture_output=True, timeout=80)
            (output / 'load-console.txt').write_text(VERIFY.safe_text(load.stdout + load.stderr, list(credentials.values())))
            result['load'] = {'requestedRate':100, 'durationSeconds':45, 'maxVUs':120, 'exitCode':load.returncode, 'scope':'Bounded local read traffic; not a capacity/SLO claim'}
            if not (output / 'load-summary.json').is_file():raise RuntimeError('Local traffic did not produce its summary')
            result['load']['summary'] = validate_load(json.loads((output / 'load-summary.json').read_text()), load.returncode)
            result['phase'] = 'post-load';recover(ctx, 'post-load')
            result['phase'] = 'final-business';result['finalBusinessSuiteInvocations'] += 1
            business = subprocess.run(['python3', 'scripts/verify-cluster.py', '--output', str(output / 'final-functional')], cwd=ROOT, env=environment, text=True, capture_output=True, timeout=300)
            (output / 'final-business.txt').write_text(VERIFY.safe_text(business.stdout + business.stderr, list(credentials.values())))
            if business.returncode:raise RuntimeError('Final single strict business suite failed')
            result['phase'] = 'preservation'
            if application_state(ctx, 'after') != before:raise RuntimeError('Application desired configuration changed')
            if LOCAL.owned_cluster()['nodeId'] != owner['nodeId']:raise RuntimeError('Owned node identity changed')
            result['applicationConfigurationUnchanged'] = True
            result.update(status='passed', phase='complete')
    except Exception as error:result['errorType'] = type(error).__name__
    finally:finish(ctx, proxy, result)
    if result['status'] != 'passed':raise SystemExit('FAIL: local recovery rehearsal; inspect sanitized evidence')
    print('PASS: local ingress recovery rehearsal; native AMD64 replay remains pending')


if __name__ == '__main__':main()
