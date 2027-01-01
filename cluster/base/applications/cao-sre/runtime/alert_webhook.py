#!/usr/bin/env python3
"""Receive allowlisted Grafana alerts for the read-only SRE crews."""

import hmac
import json
import logging
import math
import os
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

STATE = Path(os.environ.get("CAO_ALERT_STATE", "/home/cao/alert-state.json"))
TOKEN = os.environ.get("CAO_ALERT_WEBHOOK_TOKEN", "")
SCREENER = frozenset(("RealEstateScreenerUnavailable", "RealEstateScreenerFunctionalityFailed"))
# Applications whose own alerts the investigator takes. An application is its namespace.
APPLICATIONS = frozenset(("value-screener",))
APP_ALERTS = frozenset(("ApplicationBroken", "ValueScreenerRunMissing"))
INFRA = frozenset(("PlatformCanarySyntheticFailed", "RecoveryPointStale",
                   "RecoveryOffsiteStale", "LonghornDiskNotReady", "LakehouseGoldStale",
                   "PaperlessUnavailable")) | APP_ALERTS
ALLOWED = SCREENER | INFRA
# Grafana includes the full alert objects and a rendered message for up to ten alerts.
MAX_BYTES = 64 * 1024
MAX_AGE = 8 * 60 * 60  # The contact point repeats firing notifications every six hours.
LOGGER = logging.getLogger(__name__)


def alert_start(alert, timestamp):
    value = alert.get("startsAt")
    try:
        started = datetime.fromisoformat(value.replace("Z", "+00:00"))
        seconds = int(started.timestamp())
        if started.tzinfo is not None and 0 < seconds <= timestamp + 60:
            return seconds
    except (AttributeError, ValueError, OverflowError, OSError):
        pass
    return None


def active_alerts(state, timestamp):
    if not isinstance(state, dict):
        return {}
    return {key: value for key, value in state.items()
            if isinstance(value, dict) and value.get("alertname", key) in ALLOWED
            and isinstance(value.get("updated_at"), int)
            and 0 <= timestamp - value["updated_at"] <= MAX_AGE}


def apply_notification(state, payload, timestamp):
    """Keep only allowlisted state; never persist untrusted annotations or URLs."""
    alerts = payload.get("alerts") if isinstance(payload, dict) else None
    if not isinstance(alerts, list) or len(alerts) > 10:
        raise ValueError("Expected at most ten alerts")
    current = active_alerts(state, timestamp)
    for alert in alerts:
        if not isinstance(alert, dict) or not isinstance(alert.get("labels"), dict):
            raise ValueError("Invalid alert")
        name = alert["labels"].get("alertname")
        if not isinstance(name, str):
            raise ValueError("Invalid alert name")
        if name not in ALLOWED:
            continue
        fingerprint = alert.get("fingerprint", "")
        if not isinstance(fingerprint, str) or len(fingerprint) > 128:
            raise ValueError("Invalid fingerprint")
        if name in INFRA and not fingerprint:
            raise ValueError("Missing infrastructure fingerprint")
        labels = alert["labels"]
        application = labels.get("application", "")
        dataset = labels.get("dataset", "")
        if any(not isinstance(value, str) or len(value) > 80 or
               not all(c.isalnum() or c in "._-" for c in value)
               for value in (application, dataset)):
            raise ValueError("Invalid resource labels")
        if name.startswith("Recovery") and (not application or not dataset):
            # No target identity means the crew cannot establish what is stale.
            continue
        if name in APP_ALERTS and application not in APPLICATIONS:
            # Not ours to read. Dropped here, so one bad label cannot stop the gate.
            continue
        key = name if name in SCREENER else f"{name}:{fingerprint}"
        previous = current.get(key, {})
        started = alert_start(alert, timestamp)
        if (started is not None and previous.get("starts_at") is not None
                and started < previous["starts_at"]):
            continue
        if alert.get("status") == "firing":
            same_episode = (previous.get("fingerprint") == fingerprint and
                            (started is None or started == previous.get("starts_at")))
            values = alert.get("values")
            value = values.get("A") if isinstance(values, dict) else None
            observed = previous.get("first_value") if same_episode else None
            if observed is None and type(value) in (float, int) and 0 <= value <= 1e9 and math.isfinite(value):
                observed = value
            current[key] = {"fingerprint": fingerprint, "updated_at": timestamp,
                            "first_seen_at": previous.get("first_seen_at", timestamp) if same_episode else timestamp,
                            "starts_at": started or (previous.get("starts_at") if same_episode else None),
                            "first_value": observed,
                            "alertname": name, "application": application,
                            "dataset": dataset}
        elif alert.get("status") == "resolved":
            # A delayed resolved notification must not clear a newer firing.
            if current.get(key, {}).get("fingerprint") == fingerprint:
                current.pop(key, None)
        else:
            raise ValueError("Invalid alert status")
    return current


def read_state(strict=False):
    """Return stored alerts. With strict, raise if the store exists but is unreadable.

    An empty result then reliably means no alert is firing, which the recovery
    check needs before it may count an alert as absent.
    """
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        return {}


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temporary, STATE)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/alerts":
            self.send_error(404)
            return
        if not TOKEN:
            self.send_error(503)
            return
        supplied = self.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied, f"Bearer {TOKEN}"):
            self.send_error(401)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            LOGGER.warning("Rejected Grafana webhook: missing or invalid content length")
            self.send_error(400)
            return
        if length > MAX_BYTES:
            LOGGER.warning("Rejected Grafana webhook: payload exceeds byte limit")
            self.send_error(413)
            return
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete body")
            payload = json.loads(body)
            save_state(apply_notification(read_state(), payload, int(time.time())))
        except ValueError:
            LOGGER.warning("Rejected Grafana webhook: invalid alert payload")
            self.send_error(400)
            return
        except OSError:
            LOGGER.warning("Could not process Grafana webhook: I/O failure")
            self.send_error(503)
            return
        self.send_response(204)
        self.end_headers()

    def log_message(self, _format, *_args):
        # Grafana payloads and credentials must never enter pod logs.
        pass


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 9891), Handler).serve_forever()
