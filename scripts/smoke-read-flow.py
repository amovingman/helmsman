#!/usr/bin/env python3
"""Exercise login/read, telemetry, auth failures, and dependency loss over HTTP."""
import json
import os
from pathlib import Path
import queue
import secrets
import signal
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


def require(condition, message):
    if not condition:
        raise AssertionError(message)


class Service:
    def __init__(self, root, name, overrides):
        self.name = name
        self.events = []
        self.lock = threading.Lock()
        self.messages = queue.Queue()
        env = dict(os.environ, HTTP_ADDR="127.0.0.1:0", DRAIN_DELAY="0s", SHUTDOWN_TIMEOUT="3s", READ_HEADER_TIMEOUT="5s")
        env.update(overrides)
        self.process = subprocess.Popen(
            [str(root / "bin" / name)], env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
        )
        self.reader = threading.Thread(target=self.read_output, daemon=True)
        self.reader.start()

    def read_output(self):
        for line in self.process.stdout:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                event = {"event": "invalid_log"}
            with self.lock:
                self.events.append(event)
            self.messages.put(event)

    def wait_ready(self):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            require(self.process.poll() is None, self.name + " exited before startup")
            try:
                event = self.messages.get(timeout=0.1)
            except queue.Empty:
                continue
            if event.get("event") == "listening":
                self.url = "http://" + event["address"]
                return
        raise AssertionError(self.name + " did not report startup")

    def snapshot(self):
        with self.lock:
            return list(self.events)

    def stop(self):
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
        try:
            code = self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
            raise AssertionError(self.name + " did not shut down")
        finally:
            self.reader.join(timeout=2)
            self.process.stdout.close()
        return code


def main():
    root = Path(__file__).resolve().parent.parent
    password, signing_key = secrets.token_urlsafe(24), secrets.token_hex(32)
    opener = build_opener(ProxyHandler({}))
    running = []

    def launch(name, **env):
        instance = Service(root, name, env)
        running.append(instance)
        instance.wait_ready()
        return instance

    def call(base, path, data=None, token=None, request_id="smoke-read-flow"):
        headers = {"X-Request-ID": request_id}
        if token:
            headers["Authorization"] = "Bearer " + token
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
        request = Request(base + path, data=body, headers=headers)
        try:
            response = opener.open(request, timeout=7)
        except HTTPError as error:
            response = error
        with response:
            require(response.headers.get("X-Request-ID") == request_id, "Response request ID changed")
            return response.status, response.read().decode()

    try:
        auth = launch("auth", AUTH_SIGNING_KEY=signing_key, DEMO_PASSWORD=password)
        users = launch("users")
        gateway = launch("gateway", AUTH_URL=auth.url, USERS_URL=users.url, DOWNSTREAM_TIMEOUT="500ms")
        for instance in running:
            require(call(instance.url, "/readyz")[0] == 200, instance.name + " not ready")
        status, raw = call(gateway.url, "/api/login", {"username": "demo", "password": password})
        require(status == 200, "Login failed")
        token = json.loads(raw).get("token")
        require(bool(token), "Login returned no token")
        business_request_id = "smoke-authenticated-read"
        status, raw = call(gateway.url, "/api/users/user-1", token=token, request_id=business_request_id)
        require(status == 200 and json.loads(raw) == {"id": "user-1", "name": "Demo User"}, "Authenticated read failed")
        for path, bearer, expected in [
            ("/api/users/user-1", None, 401),
            ("/api/users/user-1", "invalid-token", 401),
            ("/api/users/another-user", token, 403),
        ]:
            require(call(gateway.url, path, token=bearer)[0] == expected, "Authorization boundary failed")
        status, _ = call(gateway.url, "/api/login", {"username": "demo", "password": "incorrect"})
        require(status == 401, "Invalid password was accepted")
        _, metrics = call(users.url, "/metrics")
        require('http_requests_total{service="users",method="GET",route="/users/{id}",status_class="2xx"} 1' in metrics, "Rejected requests reached users, or successful read was not counted")
        for instance in running:
            status, metrics = call(instance.url, "/metrics")
            require(status == 200 and "http_request_duration_seconds_bucket" in metrics and 'le="0.25"' in metrics, "Missing request latency histogram")
        require(users.stop() == 0, "Users did not stop cleanly")
        status, raw = call(gateway.url, "/api/users/user-1", token=token)
        require(status == 502 and json.loads(raw)["error"]["code"] == "BAD_GATEWAY", "Dependency loss was not mapped safely")
        require(call(gateway.url, "/healthz")[0] == 200, "Dependency loss broke gateway liveness")
        require(call(gateway.url, "/readyz")[0] == 200, "Dependency loss caused cascading unreadiness")
        for instance in [gateway, auth]:
            require(instance.stop() == 0, instance.name + " did not stop cleanly")
        expected_business_route = {"gateway": ("GET", "/api/users/{id}"), "auth": ("POST", "/verify"), "users": ("GET", "/users/{id}")}
        for instance in running:
            events = instance.snapshot()
            method, route = expected_business_route[instance.name]
            require(any(event.get("event") == "http_request" and event.get("requestId") == business_request_id and event.get("status") == 200 and event.get("method") == method and event.get("route") == route for event in events), "Missing correlated business request log for " + instance.name)
            encoded = json.dumps(events)
            require(not any(value in encoded for value in [password, signing_key, token]), "Sensitive data appeared in service logs")
            require(not any(event.get("event") == "invalid_log" for event in events), "Unstructured service log")
        print("PASS: three-process login/read, auth rejection, ownership, counters/histograms, correlated safe logs, dependency loss, clean exits")
    finally:
        cleanup_failed = []
        for instance in reversed(running):
            if instance.process.poll() is None:
                try:
                    instance.stop()
                except Exception:
                    cleanup_failed.append(instance.name)
        if cleanup_failed:
            message = "Cleanup failed for: " + ", ".join(cleanup_failed)
            if sys.exc_info()[0] is None:
                raise AssertionError(message)
            print(message, file=sys.stderr)


if __name__ == "__main__":
    main()
