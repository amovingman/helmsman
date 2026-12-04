#!/usr/bin/env python3
"""Verify six real service processes, order replay, and dependency failures."""
import importlib.util
import json
import os
from pathlib import Path
import secrets
import sys
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener


# Reuse the existing, independently reviewed process lifecycle helper.
spec = importlib.util.spec_from_file_location("helmsman_smoke_read", Path(__file__).with_name("smoke-read-flow.py"))
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)
Service, require = support.Service, support.require


def run_scenario(fail_notifications):
    root = Path(__file__).resolve().parent.parent
    label = "notification-failure" if fail_notifications else "success"
    password, key = secrets.token_urlsafe(24), secrets.token_hex(32)
    running = []
    opener = build_opener(ProxyHandler({}))

    def launch(name, **env):
        instance = Service(root, name, env)
        running.append(instance)
        instance.wait_ready()
        return instance

    def call(instance, path, data=None, token=None, intent=None, request_id="smoke-six"):
        headers = {"X-Request-ID": request_id}
        if token:
            headers["Authorization"] = "Bearer " + token
        if intent:
            headers["Idempotency-Key"] = intent
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
        request = Request(instance.url + path, data=body, headers=headers)
        try:
            response = opener.open(request, timeout=7)
        except HTTPError as error:
            response = error
        with response:
            require(response.headers.get("X-Request-ID") == request_id, "Response lost its request ID")
            return response.status, response.read().decode()

    def object_response(instance, path, expected, **kwargs):
        status, raw = call(instance, path, **kwargs)
        require(status == expected, instance.name + " returned an unexpected status for " + path)
        return json.loads(raw)

    def stock():
        return object_response(inventory, "/inventory/widget-1", 200)["quantity"]

    def counter(metrics, service, route, status_class):
        prefix = 'http_requests_total{service="' + service + '",method="POST",route="' + route + '",status_class="' + status_class + '"} '
        return sum(int(line[len(prefix):]) for line in metrics.splitlines() if line.startswith(prefix))

    try:
        inventory = launch("inventory")
        notifications = launch("notifications", NOTIFICATIONS_FAIL=str(fail_notifications).lower())
        orders = launch("orders", INVENTORY_URL=inventory.url, NOTIFICATIONS_URL=notifications.url, DOWNSTREAM_TIMEOUT="500ms")
        auth = launch("auth", AUTH_SIGNING_KEY=key, DEMO_PASSWORD=password)
        users = launch("users")
        gateway = launch("gateway", AUTH_URL=auth.url, USERS_URL=users.url, ORDERS_URL=orders.url, DOWNSTREAM_TIMEOUT="1500ms")
        require(len({item.name for item in running}) == 6, "Six service processes were not started")
        probes = {}
        for instance in running:
            probes[instance.name] = {path: object_response(instance, path, 200) for path in ["/healthz", "/readyz"]}
        require(stock() == 1000, "Initial inventory fixture is incorrect")
        token = object_response(gateway, "/api/login", 200, data={"username": "demo", "password": password})["token"]
        user_id = "six-" + label + "-user"
        object_response(gateway, "/api/users/user-1", 200, token=token, request_id=user_id)
        order_request_id = "six-" + label + "-order"
        intent = "six-process-order"
        created = object_response(gateway, "/api/orders", 201, data={"sku": "widget-1", "quantity": 1}, token=token, intent=intent, request_id=order_request_id)
        require(created["userId"] == "user-1" and created["status"] == "CREATED", "Created order is invalid")
        require(created["notificationStatus"] == ("FAILED" if fail_notifications else "SENT"), "Notification result was lost")
        require(stock() == 999, "Order did not reserve exactly once")
        fetched = object_response(gateway, "/api/orders/" + created["id"], 200, token=token)
        replay = object_response(gateway, "/api/orders", 201, data={"quantity": 1, "sku": "widget-1"}, token=token, intent=intent)
        require(created == fetched == replay and stock() == 999, "Read/replay changed the order or reserved again")
        conflict = object_response(gateway, "/api/orders", 409, data={"sku": "widget-1", "quantity": 2}, token=token, intent=intent)
        require(conflict["error"]["code"] == "CONFLICT", "Changed payload did not produce an intent conflict")
        object_response(gateway, "/api/orders", 401, data={"sku": "widget-1", "quantity": 1}, token="invalid-token", intent="unauthorized")
        object_response(gateway, "/api/orders", 400, data={"sku": "widget-1", "quantity": 1, "userId": "another-user"}, token=token, intent="impersonation")
        object_response(gateway, "/api/orders", 400, data={"sku": "widget-1", "quantity": 1}, token=token)
        object_response(gateway, "/api/orders/missing", 404, token=token)
        object_response(gateway, "/api/orders/order-demo", 200, token=token)
        # Direct replay proves orders forwarded the initiating key unchanged.
        object_response(inventory, "/reservations", 201, data={"sku": "widget-1", "quantity": 1}, intent=intent)
        inventory_after_replay = stock()
        require(inventory_after_replay == 999, "Initiating reservation key was not preserved")
        metrics = {}
        for instance in running:
            status, raw = call(instance, "/metrics")
            require(status == 200 and 'helmsman_service_info{service="' + instance.name + '"} 1' in raw, "Missing service metrics")
            require("http_request_duration_seconds_bucket" in raw, "Missing latency histogram")
            metrics[instance.name] = raw
        require(counter(metrics["inventory"], "inventory", "/reservations", "2xx") == 2, "Order replay or rejected input changed reservation calls")
        require(sum(counter(metrics["inventory"], "inventory", "/reservations", group) for group in ["1xx", "2xx", "3xx", "4xx", "5xx"]) == 2, "Unexpected failed reservation attempt")
        require(counter(metrics["notifications"], "notifications", "/notifications", "5xx" if fail_notifications else "2xx") == 1, "Completed order replay repeated notification delivery")
        require(sum(counter(metrics["notifications"], "notifications", "/notifications", group) for group in ["1xx", "2xx", "3xx", "4xx", "5xx"]) == 1, "Unexpected notification attempt")
        require(notifications.stop() == 0 and inventory.stop() == 0, "Dependencies did not stop cleanly")
        cached = object_response(gateway, "/api/orders", 201, data={"sku": "widget-1", "quantity": 1}, token=token, intent=intent)
        require(cached == created, "Final order replay depended on unavailable services")
        outage = object_response(gateway, "/api/orders", 502, data={"sku": "widget-1", "quantity": 1}, token=token, intent="outage-order")
        require(outage["error"]["code"] == "BAD_GATEWAY", "Reservation outage was not mapped safely")
        for instance in [gateway, orders]:
            object_response(instance, "/healthz", 200)
            object_response(instance, "/readyz", 200)
        for instance in reversed(running):
            if instance.process.poll() is None:
                require(instance.stop() == 0, instance.name + " did not stop cleanly")
        expected = {
            "gateway": ("POST", "/api/orders", 201, order_request_id),
            "auth": ("POST", "/verify", 200, order_request_id),
            "users": ("GET", "/users/{id}", 200, user_id),
            "orders": ("POST", "/orders", 201, order_request_id),
            "inventory": ("POST", "/reservations", 201, order_request_id),
            "notifications": ("POST", "/notifications", 503 if fail_notifications else 202, order_request_id),
        }
        logs = {}
        for instance in running:
            events = instance.snapshot()
            method, route, status, correlation_id = expected[instance.name]
            require(any(event.get("event") == "http_request" and event.get("method") == method and event.get("route") == route and event.get("status") == status and event.get("requestId") == correlation_id for event in events), "Missing business correlation for " + instance.name)
            encoded = json.dumps(events)
            require(not any(secret in encoded for secret in [password, key, token]), "Sensitive data in service logs")
            require(not any(event.get("event") == "invalid_log" for event in events), "Unstructured log output")
            logs[instance.name] = events
        if os.environ.get("HELMSMAN_EVIDENCE_DIR"):
            output = Path(os.environ["HELMSMAN_EVIDENCE_DIR"]) / label
            output.mkdir(parents=True, exist_ok=True)
            summary = {"scenario": label, "processes": [{"service": item.name, "pid": item.process.pid, "url": item.url, "exitCode": item.process.returncode} for item in running], "probes": probes, "createdOrder": created, "readOrder": fetched, "replayedOrder": replay, "cachedOrderDuringOutage": cached, "inventoryAfterReplay": inventory_after_replay, "reservationOutage": outage}
            (output / "results.json").write_text(json.dumps(summary, indent=2) + "\n")
            for name in metrics:
                (output / (name + ".prom")).write_text(metrics[name])
                (output / (name + ".jsonl")).write_text("".join(json.dumps(event) + "\n" for event in logs[name]))
        print("PASS: six-process " + label + ": lifecycle, order create/read/replay, stable key, auth/input rejection, telemetry/correlation, cached replay during outage, clean exits")
    finally:
        failures = []
        for instance in reversed(running):
            if instance.process.poll() is None:
                try:
                    instance.stop()
                except Exception:
                    failures.append(instance.name)
        if failures:
            message = "Cleanup failed for: " + ", ".join(failures)
            if sys.exc_info()[0] is None:
                raise AssertionError(message)
            print(message, file=sys.stderr)


if __name__ == "__main__":
    run_scenario(False)
    run_scenario(True)
