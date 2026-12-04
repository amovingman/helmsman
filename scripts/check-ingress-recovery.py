#!/usr/bin/env python3
"""Observe bounded ingress recovery using read-only fixture traffic.

Healthy application pods/HPA minima do not prove the ingress can serve traffic.
Keep every failed probe; do not retry the final write-semantics business suite.
"""
from datetime import datetime, timezone
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


INGRESS_URL = 'http://127.0.0.1:8088'


class RecoveryError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, url):
        return None


def now():
    return datetime.now(timezone.utc).isoformat()


def remaining(deadline, maximum):
    value = min(maximum, deadline - time.monotonic())
    if value <= 0:raise RecoveryError('Ingress recovery deadline expired')
    return value


def exchange(opener, path, request_id, deadline, *, password=None, token=None):
    headers = {'Host': 'helmsman.local', 'X-Request-ID': request_id}
    data = None
    if password is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps({'username': 'demo', 'password': password}).encode()
    if token is not None:
        headers['Authorization'] = 'Bearer ' + token
    request = Request(INGRESS_URL.rstrip('/') + path, data=data, headers=headers)
    with opener.open(request, timeout=remaining(deadline, 3)) as response:
        if response.status != 200:raise ProbeFailure('UnexpectedHTTPStatus', response.status)
        if response.headers.get('X-Request-ID') != request_id:raise ProbeFailure('RequestCorrelationMismatch')
        raw = response.read(65537)
        if len(raw) > 65536:
            raise RecoveryError('Oversized ingress probe response')
        return json.loads(raw)


def probe(opener, password, index, deadline):
    phase = 'login'
    try:
        login = exchange(opener, '/api/login', 'recovery-login-' + str(index), deadline, password=password)
        token = login.get('token') if isinstance(login, dict) else None
        if not isinstance(login, dict) or login.get('tokenType') != 'Bearer' or login.get('expiresIn') != 900 or not isinstance(token, str) or not token.startswith('v1.') or len(token) > 4096:
            raise ProbeFailure('LoginContractMismatch')
        phase = 'read'
        order = exchange(opener, '/api/orders/order-demo', 'recovery-read-' + str(index), deadline, token=token)
        expected = {'id': 'order-demo', 'userId': 'user-1', 'sku': 'widget-1', 'quantity': 1, 'status': 'CREATED', 'notificationStatus': 'SENT'}
        if not isinstance(order, dict) or any(order.get(key) != value for key, value in expected.items()):
            raise ProbeFailure('SeededOrderMismatch')
    except ProbeFailure as error:
        error.phase = phase
        raise
    except Exception as error:
        reason = type(error.reason).__name__ if isinstance(error, URLError) and isinstance(error.reason, BaseException) else None
        raise ProbeFailure(type(error).__name__, error.code if isinstance(error, HTTPError) else None, phase, reason) from None


class ProbeFailure(RecoveryError):
    def __init__(self, kind, status=None, phase=None, reason=None):
        super().__init__('Read-only ingress probe failed')
        self.kind, self.status = kind, status
        self.phase, self.reason = phase, reason


def run_probe(ctx, index, deadline):
    # A socket timeout alone cannot bound a trickled response body. The parent
    # kills this disposable HTTP-only worker at the remaining wall-clock bound.
    bound = remaining(deadline, 8)
    request = {'password': ctx.env['DEMO_PASSWORD'], 'index': index, 'seconds': bound, 'baseUrl': INGRESS_URL}
    environment = {k: v for k, v in os.environ.items() if k in {'PATH', 'SYSTEMROOT', 'LANG', 'LC_ALL', 'TMPDIR'}}
    environment['PYTHONDONTWRITEBYTECODE'] = '1'
    try:
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--probe'], input=json.dumps(request),
                                text=True, capture_output=True, timeout=bound, env=environment)
    except subprocess.TimeoutExpired:
        raise ProbeFailure('ProbeDeadlineExceeded') from None
    try:
        if len(result.stdout) > 4096 or result.returncode != 0:raise ValueError()
        response = json.loads(result.stdout)
        if not isinstance(response, dict):raise ValueError()
        if response.get('ok') is True:return
        kind = response['errorType'];status = response.get('httpStatus')
        phase = response.get('probePhase');reason = response.get('transportReasonType')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', kind):raise ValueError()
        if status is not None and (type(status) is not int or not 100 <= status <= 599):raise ValueError()
        if phase not in {None, 'login', 'read'}:raise ValueError()
        if reason is not None and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', reason):raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise ProbeFailure('ProbeProtocolError') from None
    raise ProbeFailure(kind, status, phase, reason)


def worker_main():
    global INGRESS_URL
    try:
        raw = sys.stdin.read(16385)
        if len(raw) > 16384:raise RecoveryError('Probe input too large')
        data = json.loads(raw);url = urlparse(data['baseUrl'])
        if url.scheme != 'http' or url.hostname != '127.0.0.1' or url.username or url.password or url.path not in {'', '/'} or url.query or url.fragment:
            raise RecoveryError('Probe must stay on loopback')
        if type(data['seconds']) not in {int, float} or not 0 < data['seconds'] <= 8:raise RecoveryError('Invalid probe bound')
        INGRESS_URL = data['baseUrl']
        opener = build_opener(ProxyHandler({}), NoRedirect())
        probe(opener, data['password'], data['index'], time.monotonic() + data['seconds'])
        result = {'ok': True}
    except Exception as error:
        result = {'ok': False, 'errorType': error.kind if isinstance(error, ProbeFailure) else type(error).__name__}
        if isinstance(error, ProbeFailure):
            if error.status is not None:result['httpStatus'] = error.status
            if error.phase is not None:result['probePhase'] = error.phase
            if error.reason is not None:result['transportReasonType'] = error.reason
        if isinstance(error, HTTPError):result['httpStatus'] = error.code
    print(json.dumps(result))


def platform_snapshot(ctx, deadline):
    def get(resource):
        bound = remaining(deadline, 4)
        command = ['kubectl', '--kubeconfig', ctx.env['KUBECONFIG'], '--context', 'kind-helmsman',
                   '--namespace', 'helmsman-platform', '--request-timeout=' + str(bound) + 's', 'get', resource, '-o', 'json']
        return json.loads(ctx.runner.command(command, timeout=bound))
    deployment = get('deployment/traefik') or {}
    status = deployment.get('status', {});desired = deployment.get('spec', {}).get('replicas', 0)
    generation = deployment.get('metadata', {}).get('generation', 0)
    healthy = desired > 0 and status.get('observedGeneration', 0) >= generation and all(status.get(key) == desired for key in ('updatedReplicas', 'readyReplicas', 'availableReplicas'))
    pods = []
    for pod in (get('pods') or {}).get('items', []):
        if pod.get('metadata', {}).get('labels', {}).get('app.kubernetes.io/name') != 'traefik':
            continue
        containers = [{'name': c['name'], 'ready': c.get('ready', False), 'restarts': c.get('restartCount', 0),
                       'waitingReason': c.get('state', {}).get('waiting', {}).get('reason'),
                       'lastTerminationReason': c.get('lastState', {}).get('terminated', {}).get('reason')}
                      for c in pod.get('status', {}).get('containerStatuses', [])]
        pods.append({'name': pod['metadata']['name'], 'terminating': bool(pod['metadata'].get('deletionTimestamp')),
                     'phase': pod.get('status', {}).get('phase'), 'containers': containers})
    healthy = healthy and any(p['phase'] == 'Running' and not p['terminating'] and p['containers'] and all(c['ready'] for c in p['containers']) for p in pods)
    return {'ready': healthy, 'deployment': {'desiredReplicas': desired, **{k: status.get(k) for k in ('observedGeneration', 'updatedReplicas', 'readyReplicas', 'availableReplicas')}}, 'pods': pods}


def wait_for_ingress(ctx, timeout=180):
    if not ctx.env.get('DEMO_PASSWORD'):raise RecoveryError('Fixture password is required')
    started = time.monotonic();deadline = started + timeout
    result = {'status': 'failed', 'startedAt': now(), 'timeoutSeconds': timeout,
              'requiredConsecutiveSuccesses': 3, 'probeHardTimeoutSeconds': 8, 'socketOperationTimeoutSeconds': 3, 'scope': 'Ingress login and seeded read; no order writes, no capacity goal', 'attempts': []}
    consecutive = 0
    try:
        while time.monotonic() - started < timeout:
            record = {'at': now(), 'elapsedSeconds': round(time.monotonic() - started, 6), 'success': False}
            try:
                record['platform'] = platform_snapshot(ctx, deadline)
                if not record['platform']['ready']:
                    raise RecoveryError('Ingress workload is not ready')
                run_probe(ctx, len(result['attempts']) + 1, deadline)
                record['success'] = True
                consecutive += 1
            except Exception as error:
                # No exception messages, request/response bodies, auth headers or
                # token values enter evidence. Preserve transport/status identity.
                consecutive = 0
                record['errorType'] = error.kind if isinstance(error, ProbeFailure) else type(error).__name__
                if isinstance(error, ProbeFailure) and error.status is not None:record['httpStatus'] = error.status
                if isinstance(error, ProbeFailure) and error.phase is not None:record['probePhase'] = error.phase
                if isinstance(error, ProbeFailure) and error.reason is not None:record['transportReasonType'] = error.reason
                if isinstance(error, HTTPError):record['httpStatus'] = error.code
            record['consecutiveSuccesses'] = consecutive
            result['attempts'].append(record)
            result['observedRecoverySeconds'] = round(time.monotonic() - started, 6)
            ctx.write('ingress-recovery.json', result)
            if consecutive == 3 and result['observedRecoverySeconds'] < timeout:
                result['status'] = 'passed'
                return result
            time.sleep(min(5, max(0, timeout - (time.monotonic() - started))))
        raise RecoveryError('Ingress did not recover within its bound; see ingress-recovery.json')
    finally:
        result['completedAt'] = now()
        result['elapsedSeconds'] = round(time.monotonic() - started, 6)
        ctx.write('ingress-recovery.json', result)


if __name__ == '__main__':
    if sys.argv[1:] != ['--probe']:raise SystemExit('Internal read-only probe worker only')
    worker_main()
