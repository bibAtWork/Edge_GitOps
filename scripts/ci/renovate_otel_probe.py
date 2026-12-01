"""Send one synthetic OTLP signal of each kind and observe the exporter requests."""

import gzip
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import URLError
from urllib.request import Request, urlopen


MARKER = "renovate_otel_smoke"
TRACE_ID = "10437295df38417aa268cb3e491fbe39"
PATHS = {"/metrics/agent", "/metrics/gateway", "/logs/v1/logs", "/traces/v1/traces"}


class Sink(BaseHTTPRequestHandler):
    observed = set()

    def do_GET(self):
        body = json.dumps(sorted(self.observed)).encode()
        self.reply(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        expected = {
            "/metrics/agent": MARKER.encode(), "/metrics/gateway": MARKER.encode(),
            "/logs/v1/logs": MARKER.encode(), "/traces/v1/traces": bytes.fromhex(TRACE_ID),
        }
        # The short metric name is stored literally by the Snappy PRW encoder.
        if self.path in expected and expected[self.path] in body:
            self.observed.add(self.path)
        self.reply(b"")

    def reply(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def fetch(url, payload=None):
    request = Request(url, data=json.dumps(payload).encode() if payload else None,
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=3) as response:
        return response.read()


def fixture():
    now = time.time_ns()
    return {
        "metrics": {"resourceMetrics": [{"scopeMetrics": [{"metrics": [{
            "name": MARKER, "gauge": {"dataPoints": [{"timeUnixNano": str(now), "asInt": "1"}]},
        }]}]}]},
        "logs": {"resourceLogs": [{"scopeLogs": [{"logRecords": [{
            "timeUnixNano": str(now), "body": {"stringValue": MARKER},
        }]}]}]},
        "traces": {"resourceSpans": [{"scopeSpans": [{"spans": [{
            "traceId": TRACE_ID, "spanId": "c07ced251478a567", "name": MARKER, "kind": 1,
            "startTimeUnixNano": str(now - 1000), "endTimeUnixNano": str(now),
        }]}]}]},
    }


def send():
    deadline = time.monotonic() + 60
    pending = {(role, signal) for role, signal in
               (("agent", "metrics"), ("gateway", "metrics"), ("agent", "logs"), ("agent", "traces"))}
    payloads = fixture()
    observed = set()
    while time.monotonic() < deadline:
        for role, signal in sorted(pending):
            try:
                body = fetch(f"http://collector-{role}:4318/v1/{signal}", payloads[signal])
                partial = json.loads(body or "{}").get("partialSuccess") or {}
                if any(int(value) > 0 for key, value in partial.items() if key.startswith("rejected")):
                    raise ValueError(f"{role} rejected synthetic {signal}")
                pending.remove((role, signal))
            except URLError:
                continue
        try:
            observed = set(json.loads(fetch("http://sink:9000/completed")))
        except URLError:
            continue
        if not pending and observed == PATHS:
            print("Synthetic metric, log and trace payloads arrived at the expected exporters.")
            return
        time.sleep(2)
    raise SystemExit(f"Missing telemetry evidence: {sorted(PATHS - observed)}")


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        HTTPServer(("0.0.0.0", 9000), Sink).serve_forever()
    else:
        send()
