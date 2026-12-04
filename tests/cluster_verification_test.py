"""Pure regression checks for cluster evidence parsing; no Kubernetes calls."""
import copy
from http.client import BadStatusLine, IncompleteRead, RemoteDisconnected
import importlib.util
import io
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError


SPEC = importlib.util.spec_from_file_location("verify_cluster", Path(__file__).resolve().parents[1] / "scripts/verify-cluster.py")
checks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checks)


class ClusterVerificationTests(unittest.TestCase):
    def test_open_transport_failures_keep_safe_classes_and_never_retry(self):
        password, token = 'private-password', 'v1.' + 'a' * 24 + '.' + 'b' * 32
        private_message = password + ' Authorization: Bearer ' + token
        cases = [
            (TimeoutError(private_message), 'TimeoutError', None),
            (ConnectionRefusedError(private_message), 'ConnectionRefusedError', None),
            (ConnectionResetError(private_message), 'ConnectionResetError', None),
            (URLError(TimeoutError(private_message)), 'URLError', 'TimeoutError'),
            (URLError(private_message), 'URLError', None),
            (RemoteDisconnected(private_message), 'RemoteDisconnected', None),
            (BadStatusLine(private_message), 'BadStatusLine', None),
        ]
        for error, kind, reason in cases:
            with self.subTest(kind=kind, reason=reason), tempfile.TemporaryDirectory() as folder:
                cluster = checks.Cluster(Path(folder), {password, token})
                cluster.opener = Mock();cluster.opener.open.side_effect = error
                with self.assertRaisesRegex(checks.CheckError, 'HTTP exchange failed for /api/login') as caught:
                    cluster.call('http://127.0.0.1:8088', '/api/login', 200, 'login-id',
                                 data={'username': 'demo', 'password': password}, token=token)
                records = [json.loads(line) for line in (Path(folder) / 'transport-failures.jsonl').read_text().splitlines()]
                self.assertEqual(len(records), 1)
                self.assertEqual(set(records[0]), {'at', 'path', 'requestId', 'phase', 'errorType', 'reasonType'})
                self.assertEqual({k: v for k, v in records[0].items() if k != 'at'},
                                 {'path': '/api/login', 'requestId': 'login-id', 'phase': 'open', 'errorType': kind, 'reasonType': reason})
                self.assertIn('open', str(caught.exception));self.assertIn(kind, str(caught.exception))
                self.assertEqual(cluster.opener.open.call_count, 1)
                raw = json.dumps(records) + str(caught.exception)
                self.assertNotIn(password, raw);self.assertNotIn(token, raw);self.assertNotIn('Authorization', raw)

    def test_body_transport_failures_are_distinct_and_keep_only_safe_metadata(self):
        secret = 'private-body-secret'
        for error, kind, reason in [(IncompleteRead(secret.encode(), 100), 'IncompleteRead', None),
                                    (TimeoutError(secret), 'TimeoutError', None),
                                    (URLError(ConnectionResetError(secret)), 'URLError', 'ConnectionResetError')]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as folder:
                response = Mock();response.status = 200;response.headers = {'X-Request-ID': 'read-id'}
                response.__enter__ = Mock(return_value=response);response.__exit__ = Mock(return_value=False)
                response.read.side_effect = error
                cluster = checks.Cluster(Path(folder), {secret});cluster.opener = Mock()
                cluster.opener.open.return_value = response
                with self.assertRaisesRegex(checks.CheckError, 'HTTP exchange failed for /api/orders/order-demo') as caught:
                    cluster.call('http://127.0.0.1:8088', '/api/orders/order-demo', 200, 'read-id')
                record = json.loads((Path(folder) / 'transport-failures.jsonl').read_text())
                self.assertEqual((record['phase'], record['errorType'], record['reasonType']), ('body', kind, reason))
                self.assertEqual(cluster.opener.open.call_count, 1)
                self.assertNotIn(secret, json.dumps(record) + str(caught.exception))

    def test_transport_evidence_redacts_private_path_and_request_id_values(self):
        secret = 'private-path-value'
        with tempfile.TemporaryDirectory() as folder:
            cluster = checks.Cluster(Path(folder), {secret});cluster.opener = Mock()
            cluster.opener.open.side_effect = TimeoutError(secret)
            with self.assertRaises(checks.CheckError) as caught:
                cluster.call('http://127.0.0.1:8088', '/api/orders/' + secret, 200, 'request-' + secret)
            raw = (Path(folder) / 'transport-failures.jsonl').read_text()
            self.assertNotIn(secret, raw + str(caught.exception))
            record = json.loads(raw)
            self.assertEqual(record['path'], '/api/orders/[REDACTED]')
            self.assertEqual(record['requestId'], 'request-[REDACTED]')

    def test_transport_failure_records_append_in_request_order(self):
        with tempfile.TemporaryDirectory() as folder:
            cluster = checks.Cluster(Path(folder), set());cluster.opener = Mock()
            cluster.opener.open.side_effect = [TimeoutError(), ConnectionRefusedError()]
            for request_id in ('first', 'second'):
                with self.assertRaises(checks.CheckError):
                    cluster.call('http://127.0.0.1:8088', '/api/login', 200, request_id)
            records = [json.loads(line) for line in (Path(folder) / 'transport-failures.jsonl').read_text().splitlines()]
            self.assertEqual([record['requestId'] for record in records], ['first', 'second'])
            self.assertEqual([record['errorType'] for record in records], ['TimeoutError', 'ConnectionRefusedError'])
            self.assertEqual(cluster.opener.open.call_count, 2)

    def test_http_status_correlation_and_json_contract_errors_remain_distinct(self):
        cases = [(503, 'request-id', b'{}', 'Unexpected HTTP status'),
                 (200, 'wrong-id', b'{}', 'Response lost request ID'),
                 (200, 'request-id', b'not-json', 'Invalid JSON response')]
        for status, request_id, body, message in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as folder:
                headers = {'X-Request-ID': request_id}
                cluster = checks.Cluster(Path(folder), set());cluster.opener = Mock()
                cluster.opener.open.side_effect = HTTPError('http://127.0.0.1:8088/api/login', status, 'ignored', headers, io.BytesIO(body))
                with self.assertRaisesRegex(checks.CheckError, message):
                    cluster.call('http://127.0.0.1:8088', '/api/login', 200, 'request-id')
                self.assertEqual(cluster.opener.open.call_count, 1)
                self.assertFalse((Path(folder) / 'transport-failures.jsonl').exists())

    def test_expected_http_error_response_still_returns_its_json(self):
        with tempfile.TemporaryDirectory() as folder:
            cluster = checks.Cluster(Path(folder), set());cluster.opener = Mock()
            cluster.opener.open.side_effect = HTTPError('http://127.0.0.1:8088/api/orders', 401, 'ignored',
                                                       {'X-Request-ID': 'rejected-id'}, io.BytesIO(b'{"error":{"code":"UNAUTHORIZED"}}'))
            self.assertEqual(cluster.call('http://127.0.0.1:8088', '/api/orders', 401, 'rejected-id'),
                             {'error': {'code': 'UNAUTHORIZED'}})
            self.assertEqual(cluster.opener.open.call_count, 1)
            self.assertFalse((Path(folder) / 'transport-failures.jsonl').exists())

    def test_parameterized_business_route_matches_real_metric_labels(self):
        # A canonical route includes braces inside a quoted Prometheus label.
        metric = 'http_requests_total{service="users",method="GET",route="/users/{id}",status_class="2xx"} 1\n'
        self.assertEqual(checks.metric_count([metric], "users", "GET", "/users/{id}"), 1)

    def test_metrics_aggregate_replicas_and_ignore_other_routes_or_statuses(self):
        first = '\n'.join([
            'http_requests_total{service="gateway",method="GET",route="/api/users/{id}",status_class="2xx"} 2',
            'http_requests_total{service="gateway",method="GET",route="/api/users/{id}",status_class="4xx"} 20',
            'http_requests_total{service="gateway",method="GET",route="/api/orders/{id}",status_class="2xx"} 10',
            'http_requests_total{service="users",method="GET",route="/api/users/{id}",status_class="2xx"} 10',
        ])
        second = 'http_requests_total{status_class="2xx",route="/api/users/{id}",method="GET",service="gateway"} 3\n'
        self.assertEqual(checks.metric_count([first, second], "gateway", "GET", "/api/users/{id}"), 5)

    def test_matching_counters_reject_nonfinite_or_negative_values(self):
        for value in ["NaN", "Inf", "+Inf", "-Inf", "-1", "invalid"]:
            with self.subTest(value=value), self.assertRaises(checks.CheckError):
                checks.metric_count(['http_requests_total{service="users",method="GET",route="/users/{id}",status_class="2xx"} ' + value], "users", "GET", "/users/{id}")


    def application_pods(self):
        pods = []
        for service in checks.SERVICES:
            for index in range(2 if service == "gateway" else 1):
                pods.append({"metadata": {"name": service + "-current-" + str(index), "namespace": "helmsman", "labels": {"app.kubernetes.io/name": service}},
                             "status": {"phase": "Running", "containerStatuses": [{"name": service, "ready": True, "imageID": "containerd://sha256:" + "a" * 64}]}})
        return pods

    def test_pod_settling_waits_until_draining_predecessors_are_gone(self):
        settled = self.application_pods()
        draining = copy.deepcopy(settled[1])
        draining["metadata"].update(name="gateway-draining", deletionTimestamp="2026-11-24T23:00:00Z")
        replies = [settled + [draining], settled]
        calls = []
        clock = [0.0]

        class FakeCluster:
            def json(self, *args, **kwargs):
                calls.append(args)
                return {"items": copy.deepcopy(replies[min(len(calls) - 1, 1)])}

        with tempfile.TemporaryDirectory() as folder:
            cluster = FakeCluster()
            cluster.output = Path(folder)
            with patch.object(checks.time, "monotonic", side_effect=lambda: clock[0]), patch.object(checks.time, "sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
                result = checks.ready_pods(cluster)
            self.assertEqual(len(calls), 2)
            observations = json.loads((cluster.output / "pods-observations.json").read_text())
            saved = json.loads((cluster.output / "pods.json").read_text())
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(result), 7)
        self.assertFalse(any(pod["metadata"].get("deletionTimestamp") for pod in result))
        self.assertEqual(saved, result)
        self.assertEqual(len(observations["observations"]), 2)
        self.assertTrue(observations["observations"][0]["problem"])
        self.assertIsNone(observations["observations"][-1]["problem"])

    def test_pod_settling_times_out_and_preserves_the_last_snapshot(self):
        pods = self.application_pods()
        pods[1]["metadata"]["deletionTimestamp"] = "2026-11-24T23:00:00Z"
        clock = [0.0]
        calls = []

        class FakeCluster:
            def json(self, *args, **kwargs):
                calls.append(args)
                return {"items": copy.deepcopy(pods)}

        with tempfile.TemporaryDirectory() as folder:
            cluster = FakeCluster()
            cluster.output = Path(folder)
            with patch.object(checks.time, "monotonic", side_effect=lambda: clock[0]), patch.object(checks.time, "sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
                with self.assertRaisesRegex(checks.CheckError, "did not settle"):
                    checks.ready_pods(cluster)
            saved = json.loads((cluster.output / "pods.json").read_text())
            observations = json.loads((cluster.output / "pods-observations.json").read_text())
        self.assertEqual(clock[0], 45)
        self.assertGreater(len(calls), 1)
        self.assertEqual(saved[1]["metadata"]["deletionTimestamp"], "2026-11-24T23:00:00Z")
        self.assertTrue(observations["observations"][-1]["problem"])
        self.assertEqual(observations["timeoutSeconds"], 45)


if __name__ == "__main__":
    unittest.main()
