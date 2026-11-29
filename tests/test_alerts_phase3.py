"""Tests for retrace.alerts — Phase 3 Alert Routing & Notification.

Covers AlertChannel implementations, RateLimiter, AlertManager routing
by severity, and the module-level configure/send_alert helpers.
"""

import io
import logging
import time
import unittest
from unittest.mock import patch

from retrace.alerts import (
    AlertChannel,
    AlertManager,
    ConsoleChannel,
    LogChannel,
    RateLimiter,
    configure,
    send_alert,
    get_default_manager,
)


class CaptureChannel(AlertChannel):
    """Channel that captures sent alerts in memory."""

    name = "capture"

    def __init__(self):
        self.sent = []

    def send(self, alert):
        self.sent.append(dict(alert))
        return True


class FailingChannel(AlertChannel):
    """Channel that always raises."""

    name = "failing"

    def send(self, alert):
        raise RuntimeError("boom")


class TestRateLimiter(unittest.TestCase):
    def test_allows_under_limit(self):
        rl = RateLimiter({"console": 60})
        self.assertTrue(rl.allow("console"))

    def test_blocks_over_limit(self):
        rl = RateLimiter({"console": 1})
        self.assertTrue(rl.allow("console"))
        self.assertFalse(rl.allow("console"))

    def test_different_channels_independent(self):
        rl = RateLimiter({"a": 1, "b": 1})
        self.assertTrue(rl.allow("a"))
        self.assertFalse(rl.allow("a"))
        self.assertTrue(rl.allow("b"))  # separate bucket


class TestConsoleChannel(unittest.TestCase):
    def test_send_prints(self):
        ch = ConsoleChannel()
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            ok = ch.send({"severity": "high", "rule": "sudo-use", "message": "sudo used", "ts": time.time()})
        self.assertTrue(ok)
        self.assertIn("HIGH", buf.getvalue())
        self.assertIn("sudo-use", buf.getvalue())


class TestLogChannel(unittest.TestCase):
    def test_send_logs(self):
        ch = LogChannel()
        records = []

        class H(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        logger = logging.getLogger("retrace.alerts")
        logger.addHandler(H())
        logger.setLevel(logging.WARNING)
        try:
            ok = ch.send({"severity": "critical", "rule": "reverse-shell", "message": "shell", "count": 2})
        finally:
            logger.removeHandler(H())
        self.assertTrue(ok)
        self.assertTrue(any("CRITICAL" in r and "reverse-shell" in r for r in records))


class TestAlertManager(unittest.TestCase):
    def setUp(self):
        self.capture = CaptureChannel()
        self.manager = AlertManager(
            channels={"capture": self.capture},
            severity_map={"critical": ["capture"], "info": ["log"]},
        )

    def test_routes_to_correct_channels(self):
        results = self.manager.route({"severity": "critical", "rule": "x", "message": "m"})
        self.assertTrue(results.get("capture"))
        self.assertEqual(len(self.capture.sent), 1)
        self.assertEqual(self.capture.sent[0]["rule"], "x")

    def test_unknown_severity_defaults_to_log(self):
        results = self.manager.route({"severity": "weird", "rule": "x", "message": "m"})
        # "log" channel is always registered by default
        self.assertIn("log", results)

    def test_channel_exception_does_not_crash(self):
        self.manager.channels["boom"] = FailingChannel()
        self.manager.severity_map["critical"] = ["boom", "capture"]
        results = self.manager.route({"severity": "critical", "rule": "x", "message": "m"})
        self.assertFalse(results.get("boom"))
        self.assertTrue(results.get("capture"))

    def test_rate_limit_drops(self):
        self.manager.limiter = RateLimiter({"capture": 1})
        self.manager.route({"severity": "critical", "rule": "x", "message": "m"})
        results = self.manager.route({"severity": "critical", "rule": "x", "message": "m2"})
        self.assertFalse(results.get("capture"))
        stats = self.manager.stats()
        self.assertEqual(stats["sent"], 1)
        self.assertEqual(stats["dropped"], 1)


class TestModuleHelpers(unittest.TestCase):
    def test_configure_and_send(self):
        capture = CaptureChannel()
        mgr = configure(channels={"cap": capture}, severity_map={"high": ["cap"]})
        self.assertIs(mgr, get_default_manager())
        results = send_alert({"severity": "high", "rule": "r", "message": "m"})
        self.assertTrue(results.get("cap"))
        self.assertEqual(len(capture.sent), 1)


if __name__ == "__main__":
    unittest.main()
