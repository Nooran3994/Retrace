"""Alert routing and notification (Phase 3: Alert Routing & Notification).

Enterprise alerting for terminal intelligence: severity-based routing,
deduplication, rate-limiting, and pluggable notification channels.
Nothing leaves the machine unless the user explicitly configures a
channel (webhook, pager, etc.).
"""

from __future__ import annotations

import json
import logging
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

log = logging.getLogger("retrace.alerts")

# ---------------------------------------------------------------------------
# Severity routing
# ---------------------------------------------------------------------------

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "info": 3}

# Default routing: which channels fire per severity.
# critical -> console + log + escalation
# high     -> console + log
# medium   -> log
# info     -> log
DEFAULT_SEVERITY_MAP: dict[str, list[str]] = {
    "critical": ["console", "log", "escalation"],
    "high": ["console", "log"],
    "medium": ["log"],
    "info": ["log"],
    "low": ["log"],
}

# Default rate limits per channel (alerts per minute).
DEFAULT_RATE_LIMITS: dict[str, int] = {
    "console": 60,
    "log": 60,
    "webhook": 30,
    "pagerduty": 10,
    "slack": 20,
    "escalation": 5,
}


# ---------------------------------------------------------------------------
# Channel interface
# ---------------------------------------------------------------------------

class AlertChannel(ABC):
    """A notification channel. Implement send(alert) -> bool."""

    name: str = "base"

    @abstractmethod
    def send(self, alert: dict) -> bool:
        """Send ``alert`` to the channel. Returns True on success."""


class ConsoleChannel(AlertChannel):
    """Print alerts to stdout (for on-call terminals)."""

    name = "console"

    def send(self, alert: dict) -> bool:
        sev = alert.get("severity", "info").upper()
        rule = alert.get("rule", "unknown")
        msg = alert.get("message", "")
        ts = time.strftime("%H:%M:%S", time.localtime(alert.get("ts", time.time())))
        print(f"[ALERT] {sev} {rule} ({ts}): {msg}")
        return True


class LogChannel(AlertChannel):
    """Write alerts to the Python logging subsystem."""

    name = "log"

    def send(self, alert: dict) -> bool:
        sev = alert.get("severity", "info").upper()
        rule = alert.get("rule", "unknown")
        msg = alert.get("message", "")
        count = alert.get("count", 1)
        prevention = alert.get("prevention")
        extra = f" [prevented: {prevention}]" if prevention else ""
        log.warning(
            "ALERT %s %s (x%d)%s",
            sev,
            rule,
            count,
            extra,
        )
        return True


class WebhookChannel(AlertChannel):
    """POST alert JSON to a user-configured webhook URL."""

    name = "webhook"

    def __init__(self, url: str, timeout: float = 5.0):
        self.url = url
        self.timeout = timeout

    def send(self, alert: dict) -> bool:
        import urllib.request

        try:
            data = json.dumps(alert).encode("utf-8")
            req = urllib.request.Request(
                self.url,
                data=data,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status < 300
        except Exception:
            return False


class PagerDutyChannel(AlertChannel):
    """PagerDuty Events API v2 stub. Configure your integration key."""

    name = "pagerduty"

    def __init__(self, integration_key: str):
        self.integration_key = integration_key

    def send(self, alert: dict) -> bool:
        import urllib.request

        try:
            payload = {
                "routing_key": self.integration_key,
                "event_action": "trigger",
                "dedup_key": f"retrace:{alert.get('rule')}:{alert.get('severity')}",
                "payload": {
                    "summary": alert.get("message", "Retrace alert"),
                    "severity": alert.get("severity", "info"),
                    "source": "retrace",
                    "group": "terminal-intelligence",
                    "class": alert.get("rule", "unknown"),
                    "custom_details": {
                        "rule": alert.get("rule"),
                        "count": alert.get("count", 1),
                        "first_ts": alert.get("first_ts"),
                        "last_ts": alert.get("last_ts"),
                        "prevention": alert.get("prevention"),
                    },
                },
            }
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                "https://events.pagerduty.com/v2/enqueue",
                data=data,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status < 300
        except Exception:
            return False


class SlackChannel(AlertChannel):
    """Slack incoming webhook stub."""

    name = "slack"

    def __init__(self, webhook_url: str):
        self.webhook_url = webhook_url

    def send(self, alert: dict) -> bool:
        import urllib.request

        try:
            text = (
                f"*Retrace Alert* `{alert.get('severity', 'info')}` "
                f"`{alert.get('rule', 'unknown')}`: {alert.get('message', '')}"
            )
            payload = {"text": text}
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                self.webhook_url,
                data=data,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status < 300
        except Exception:
            return False


# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------

class RateLimiter:
    """Token-bucket rate limiter per channel name."""

    def __init__(self, limits: dict[str, int]):
        self.limits = limits
        self._tokens: dict[str, float] = {}
        self._last: dict[str, float] = {}

    def allow(self, channel: str) -> bool:
        now = time.time()
        limit = self.limits.get(channel, 60)
        tokens = self._tokens.get(channel, float(limit))
        last = self._last.get(channel, now)
        # Refill tokens based on elapsed time.
        elapsed = now - last
        tokens = min(limit, tokens + elapsed * limit / 60.0)
        if tokens >= 1:
            tokens -= 1
            self._tokens[channel] = tokens
            self._last[channel] = now
            return True
        self._tokens[channel] = tokens
        self._last[channel] = now
        return False


# ---------------------------------------------------------------------------
# Alert manager
# ---------------------------------------------------------------------------

class AlertManager:
    """Routes alerts to channels by severity, with rate limiting."""

    def __init__(
        self,
        channels: dict[str, AlertChannel] | None = None,
        severity_map: dict[str, list[str]] | None = None,
        rate_limits: dict[str, int] | None = None,
    ):
        self.channels: dict[str, AlertChannel] = dict(channels or {})
        # Always register built-ins if not provided.
        self.channels.setdefault("console", ConsoleChannel())
        self.channels.setdefault("log", LogChannel())
        self.severity_map: dict[str, list[str]] = dict(severity_map or DEFAULT_SEVERITY_MAP)
        self.limiter = RateLimiter(rate_limits or DEFAULT_RATE_LIMITS)
        self._sent_count = 0
        self._dropped_count = 0

    def route(self, alert: dict) -> dict[str, bool]:
        """Send ``alert`` to every channel in its severity route.

        Returns {channel_name: success_bool}.
        """
        severity = alert.get("severity", "info")
        targets = self.severity_map.get(severity, ["log"])
        results: dict[str, bool] = {}
        for name in targets:
            channel = self.channels.get(name)
            if channel is None:
                results[name] = False
                continue
            if not self.limiter.allow(name):
                self._dropped_count += 1
                results[name] = False
                continue
            try:
                ok = channel.send(alert)
            except Exception:
                ok = False
            results[name] = ok
            if ok:
                self._sent_count += 1
        return results

    def stats(self) -> dict:
        return {"sent": self._sent_count, "dropped": self._dropped_count}


# ---------------------------------------------------------------------------
# Default manager (module-level, configured by the user)
# ---------------------------------------------------------------------------

_default_manager: AlertManager | None = None


def get_default_manager() -> AlertManager:
    global _default_manager
    if _default_manager is None:
        _default_manager = AlertManager()
    return _default_manager


def configure(
    channels: dict[str, AlertChannel] | None = None,
    severity_map: dict[str, list[str]] | None = None,
    rate_limits: dict[str, int] | None = None,
) -> AlertManager:
    global _default_manager
    _default_manager = AlertManager(
        channels=channels, severity_map=severity_map, rate_limits=rate_limits
    )
    return _default_manager


def send_alert(alert: dict) -> dict[str, bool]:
    """Convenience: route ``alert`` through the default manager."""
    return get_default_manager().route(alert)
