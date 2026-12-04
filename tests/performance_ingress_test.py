"""Data-plane recovery cannot be inferred from idle application replicas."""
import copy
import importlib.util
import io
import json
import threading
import time as real_time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('performance_ingress_test_helper', ROOT / 'scripts/check-ingress-recovery.py')
RECOVERY = importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(RECOVERY)


class Clock:
    def __init__(self):self.value = 0
    def now(self):return self.value
    def sleep(self, seconds):self.value += seconds


class Response(io.BytesIO):
    def __init__(self, data, request):
        super().__init__(json.dumps(data).encode())
        self.status = 200;self.headers = {'X-Request-ID': request.get_header('X-request-id')}


def context():
    ctx = Mock();ctx.env = {'DEMO_PASSWORD': 'private-password', 'KUBECONFIG': '/private/owned-kubeconfig'}
    deployment = {'metadata': {'generation': 1}, 'spec': {'replicas': 1},
                  'status': {'observedGeneration': 1, 'updatedReplicas': 1, 'readyReplicas': 1, 'availableReplicas': 1}}
    pods = {'items': [{'metadata': {'name': 'traefik-a', 'labels': {'app.kubernetes.io/name': 'traefik'}},
                       'status': {'phase': 'Running', 'containerStatuses': [{'name': 'traefik', 'ready': True, 'restartCount': 2,
                                  'lastState': {'terminated': {'reason': 'OOMKilled'}}}]}}]}
    ctx.runner.command.side_effect = lambda args, **kw: json.dumps(deployment if 'deployment/traefik' in args else pods)
    saved = []
    ctx.write.side_effect = lambda name, value: saved.append(copy.deepcopy(value))
    return ctx, saved


def responder(request, **kwargs):
    if request.full_url.endswith('/api/login'):
        return Response({'token': 'v1.private-token', 'tokenType': 'Bearer', 'expiresIn': 900}, request)
    return Response({'id': 'order-demo', 'userId': 'user-1', 'sku': 'widget-1', 'quantity': 1,
                     'status': 'CREATED', 'notificationStatus': 'SENT'}, request)


class IngressRecoveryTests(unittest.TestCase):
    def execute(self, ctx, opener, clock, timeout=180):
        with patch.object(RECOVERY, 'run_probe', side_effect=lambda c, i, d: RECOVERY.probe(opener, c.env['DEMO_PASSWORD'], i, d)), \
             patch.object(RECOVERY.time, 'monotonic', side_effect=clock.now), \
             patch.object(RECOVERY.time, 'sleep', side_effect=clock.sleep):
            return RECOVERY.wait_for_ingress(ctx, timeout)

    def test_healthy_pods_do_not_hide_transport_failures_and_a_stable_read_path_is_required(self):
        ctx, saved = context();clock = Clock();opener = Mock();calls = [0]
        def flaky(request, **kwargs):
            calls[0] += 1
            if calls[0] in {1, 4}:raise TimeoutError('Never serialize private-password v1.private-token')
            return responder(request, **kwargs)
        opener.open.side_effect = flaky
        result = self.execute(ctx, opener, clock)
        self.assertEqual(result['status'], 'passed')
        self.assertEqual([a['success'] for a in result['attempts']], [False, True, False, True, True, True])
        self.assertEqual(result['observedRecoverySeconds'], 25)
        self.assertEqual(result['attempts'][0]['platform']['pods'][0]['containers'][0]['lastTerminationReason'], 'OOMKilled')
        raw = json.dumps(saved)
        self.assertNotIn('private-password', raw);self.assertNotIn('v1.private-token', raw)
        self.assertTrue(all(c.kwargs['timeout'] <= 3 for c in opener.open.call_args_list))
        self.assertTrue(all(c.kwargs['timeout'] <= 4 for c in ctx.runner.command.call_args_list))
        self.assertTrue(all(c.args[0].get_method() == 'GET' for c in opener.open.call_args_list if '/api/orders/' in c.args[0].full_url))

    def test_no_pass_when_the_deadline_expires_even_with_three_late_successes(self):
        ctx, saved = context();clock = Clock();opener = Mock()
        def late(request, **kwargs):
            if clock.value >= 10:clock.value += 20
            return responder(request, **kwargs)
        opener.open.side_effect = late
        with self.assertRaises(RECOVERY.RecoveryError):self.execute(ctx, opener, clock, timeout=12)
        self.assertEqual(saved[-1]['status'], 'failed')

    def test_permanent_failure_is_bounded_and_failed_attempts_survive(self):
        ctx, saved = context();clock = Clock();opener = Mock()
        opener.open.side_effect = HTTPError('http://127.0.0.1:8088/api/login', 503, 'private-password', {}, None)
        with self.assertRaises(RECOVERY.RecoveryError):self.execute(ctx, opener, clock, timeout=11)
        self.assertEqual(clock.value, 11)
        self.assertEqual(len(saved[-1]['attempts']), 3)
        self.assertTrue(all(a['httpStatus'] == 503 for a in saved[-1]['attempts']))
        self.assertNotIn('private-password', json.dumps(saved))

    def test_failure_stage_and_wrapped_transport_class_survive_without_private_messages(self):
        for phase in ('login', 'read'):
            ctx, saved = context();clock = Clock();opener = Mock()
            def failed(request, **kwargs):
                if (phase == 'login' and request.full_url.endswith('/api/login')) or (phase == 'read' and '/api/orders/' in request.full_url):
                    raise URLError(ConnectionRefusedError('private-password v1.private-token'))
                return responder(request, **kwargs)
            opener.open.side_effect = failed
            with self.subTest(phase=phase), self.assertRaises(RECOVERY.RecoveryError):self.execute(ctx, opener, clock, timeout=6)
            attempt = saved[-1]['attempts'][0]
            self.assertEqual(attempt['probePhase'], phase)
            self.assertEqual(attempt['errorType'], 'URLError')
            self.assertEqual(attempt['transportReasonType'], 'ConnectionRefusedError')
            self.assertNotIn('private-password', json.dumps(saved));self.assertNotIn('v1.private-token', json.dumps(saved))

    def test_bad_order_or_login_contract_cannot_satisfy_recovery(self):
        for field, value in [('tokenType', 'Other'), ('expiresIn', 1), ('id', 'wrong-order'), ('status', 'FAILED')]:
            ctx, saved = context();clock = Clock();opener = Mock()
            def wrong(request, **kwargs):
                good = responder(request, **kwargs);data = json.loads(good.getvalue())
                if field in data:data[field] = value
                return Response(data, request)
            opener.open.side_effect = wrong
            with self.subTest(field=field), self.assertRaises(RECOVERY.RecoveryError):self.execute(ctx, opener, clock, timeout=6)
            self.assertEqual(saved[-1]['status'], 'failed')
            self.assertEqual(saved[-1]['attempts'][0]['probePhase'], 'login' if field in {'tokenType', 'expiresIn'} else 'read')
            self.assertEqual(saved[-1]['attempts'][0]['errorType'], 'LoginContractMismatch' if field in {'tokenType', 'expiresIn'} else 'SeededOrderMismatch')

    def test_real_worker_is_killed_when_an_http_body_trickles_past_the_wall_clock_bound(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):pass
            def do_POST(self):
                self.send_response(200);self.send_header('X-Request-ID', self.headers['X-Request-ID'])
                self.send_header('Content-Length', '100');self.end_headers()
                try:
                    for _ in range(50):self.wfile.write(b' ');self.wfile.flush();real_time.sleep(.1)
                except (BrokenPipeError, ConnectionResetError):pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
        ctx, _ = context();start = real_time.monotonic()
        try:
            with patch.object(RECOVERY, 'INGRESS_URL', 'http://127.0.0.1:' + str(server.server_port)):
                with self.assertRaises(RECOVERY.ProbeFailure) as caught:
                    RECOVERY.run_probe(ctx, 1, start + .6)
            self.assertEqual(caught.exception.kind, 'ProbeDeadlineExceeded')
            self.assertLess(real_time.monotonic() - start, 2)
        finally:server.shutdown();server.server_close();thread.join(timeout=2)

    def test_real_worker_validates_login_read_headers_and_refuses_external_targets(self):
        seen = [];failure_phase = [None]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):pass
            def send(self, data):
                body = json.dumps(data).encode();self.send_response(200)
                self.send_header('X-Request-ID', self.headers['X-Request-ID']);self.send_header('Content-Length', str(len(body)))
                self.end_headers();self.wfile.write(body)
            def do_POST(self):
                seen.append((self.command, self.path, self.headers.get('Host')))
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if body != {'username': 'demo', 'password': 'private-password'}:raise AssertionError('Wrong fixture credentials')
                if failure_phase[0] == 'login':
                    self.send_response(503);self.send_header('Content-Length', '0');self.end_headers();return
                self.send({'token': 'v1.private-token', 'tokenType': 'Bearer', 'expiresIn': 900})
            def do_GET(self):
                seen.append((self.command, self.path, self.headers.get('Authorization')))
                if failure_phase[0] == 'read':
                    self.send_response(503);self.send_header('Content-Length', '0');self.end_headers();return
                self.send({'id': 'order-demo', 'userId': 'user-1', 'sku': 'widget-1', 'quantity': 1,
                           'status': 'CREATED', 'notificationStatus': 'SENT'})
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start();ctx, _ = context()
        try:
            with patch.object(RECOVERY, 'INGRESS_URL', 'http://127.0.0.1:' + str(server.server_port)):
                RECOVERY.run_probe(ctx, 1, real_time.monotonic() + 5)
            self.assertEqual(seen, [('POST', '/api/login', 'helmsman.local'),
                                    ('GET', '/api/orders/order-demo', 'Bearer v1.private-token')])
            with patch.object(RECOVERY, 'INGRESS_URL', 'https://example.com'):
                with self.assertRaises(RECOVERY.ProbeFailure) as caught:RECOVERY.run_probe(ctx, 2, real_time.monotonic() + 5)
            self.assertEqual(caught.exception.kind, 'RecoveryError')
            self.assertNotIn('private-password', str(caught.exception));self.assertEqual(len(seen), 2)
            for phase in ('login', 'read'):
                failure_phase[0] = phase
                with patch.object(RECOVERY, 'INGRESS_URL', 'http://127.0.0.1:' + str(server.server_port)):
                    with self.assertRaises(RECOVERY.ProbeFailure) as caught:RECOVERY.run_probe(ctx, 3, real_time.monotonic() + 5)
                self.assertEqual((caught.exception.kind, caught.exception.status, caught.exception.phase), ('HTTPError', 503, phase))
        finally:server.shutdown();server.server_close();thread.join(timeout=2)

    def test_unready_ingress_or_missing_secret_never_sends_business_requests(self):
        ctx, saved = context();clock = Clock();opener = Mock()
        ctx.runner.command.side_effect = lambda *args, **kwargs: '{}'
        with self.assertRaises(RECOVERY.RecoveryError):self.execute(ctx, opener, clock, timeout=6)
        opener.open.assert_not_called()
        ctx.env.pop('DEMO_PASSWORD')
        with self.assertRaises(RECOVERY.RecoveryError):self.execute(ctx, opener, clock)


if __name__ == '__main__':unittest.main()
