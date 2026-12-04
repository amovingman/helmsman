#!/usr/bin/env python3
"""Check the compiled gateway over HTTP, including real SIGTERM/draining."""
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import threading
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def main():
    root = Path(__file__).resolve().parent.parent
    env = dict(os.environ, HTTP_ADDR="127.0.0.1:0", DRAIN_DELAY="3s", SHUTDOWN_TIMEOUT="3s", READ_HEADER_TIMEOUT="5s")
    process = subprocess.Popen(
        [str(root / "bin/gateway")], env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True,
    )
    lines = queue.Queue()

    def read_output():
        for line in process.stdout:
            lines.put(line)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    opener = build_opener(ProxyHandler({}))
    try:
        deadline = time.monotonic() + 10
        address = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError("Gateway exited before startup")
            try:
                event = json.loads(lines.get(timeout=0.1))
            except queue.Empty:
                continue
            if event.get("event") == "listening":
                address = event["address"]
                break
        if address is None:
            raise AssertionError("Gateway did not report its bound address")

        def get(path):
            try:
                response = opener.open("http://" + address + path, timeout=2)
            except HTTPError as error:
                response = error
            with response:
                return response.status, response.headers, response.read().decode()

        for path, expected in [("/healthz", "ok"), ("/readyz", "ready")]:
            status, headers, body = get(path)
            require(status == 200 and json.loads(body)["status"] == expected, (path, status, body))
            require(headers.get("X-Request-ID"), "Missing request ID")
        status, _, body = get("/metrics")
        require(status == 200 and 'helmsman_service_info{service="gateway"} 1' in body, "Missing service metric")
        process.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + 2
        while True:
            status, _, body = get("/readyz")
            if status == 503:
                require(json.loads(body)["error"]["code"] == "NOT_READY", "Unexpected readiness error")
                break
            if time.monotonic() >= deadline:
                raise AssertionError("Readiness did not drop during drain")
            time.sleep(0.01)
        require(get("/healthz")[0] == 200, "Liveness failed during drain")
        require(get("/metrics")[0] == 200, "Metrics unavailable during drain")
        require(process.wait(timeout=8) == 0, "Gateway exited unsuccessfully")
        print("PASS: health, readiness, metrics, request IDs, SIGTERM drain, clean exit")
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        reader.join(timeout=2)
        process.stdout.close()


if __name__ == "__main__":
    main()
