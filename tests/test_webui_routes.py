"""Tests for Phase 4 API routes wired into retrace.webui.

Covers remotes CRUD, config GET/PUT, detectors GET/PUT, job status,
and report export (HTML/CSV/JSON).
A real ThreadingHTTPServer is bound to a random port and exercised with
urllib. Production data is never touched: webui.connect is patched to a
factory returning a fresh in-memory SQLite connection per request, remote.*
functions are patched to an in-memory store, and config/detectors file
paths are redirected to temp files.
"""

import json
import shutil
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from retrace.db import connect
import retrace.remote as remote_mod
import retrace.settings as settings_mod
import retrace.webui as webui


# ---------------------------------------------------------------------------
# Temp file paths for config and detectors (isolated from production data)
# ---------------------------------------------------------------------------

_tmpdir = tempfile.mkdtemp(prefix="retrace-test-")
_config_path = Path(_tmpdir) / "models.config.json"
_detectors_path = Path(_tmpdir) / "detectors.json"

_config_path.write_text(
    json.dumps({"model": {"provider": "null", "model": "", "url": "", "timeout_s": 60, "max_input_chars": 12000, "enabled": False}})
)
_detectors_path.write_text(json.dumps([]))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class WebUITestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Patch connect -> fresh in-memory SQLite per call (avoids
        # cross-thread SQLite usage by the HTTP server threads).
        cls._conn_patcher = patch.object(webui, "connect", lambda *a, **k: connect(":memory:"))
        cls._conn_patcher.start()

        # Patch settings.connect too, so background jobs (action_detect, etc.)
        # also hit the in-memory DB instead of the real one.
        cls._settings_conn_patcher = patch.object(settings_mod, "connect", lambda *a, **k: connect(":memory:"))
        cls._settings_conn_patcher.start()

        # Patch config path -> temp file. models.load_config reads
        # models.config_path at call time, so patch there.
        cls._config_patcher = patch(
            "retrace.models.config_path", lambda: _config_path
        )
        cls._config_patcher.start()

        # Patch detectors default path -> temp file. detectors.load_rules reads
        # detectors.DEFAULT_CONFIG_PATH at call time, so patch there.
        cls._detectors_patcher = patch(
            "retrace.detectors.DEFAULT_CONFIG_PATH", _detectors_path
        )
        cls._detectors_patcher.start()

        # Patch remote.* -> in-memory store (class attribute so setUp can reset).
        cls._remotes: dict = {}

        def _fake_load_hosts():
            return list(cls._remotes.values())

        def _fake_add_host(name, host, user=None, port=22):
            if name in cls._remotes:
                raise ValueError(f"remote '{name}' already exists")
            cls._remotes[name] = {"name": name, "host": host, "user": user, "port": port}
            return cls._remotes[name]

        def _fake_remove_host(name):
            if name in cls._remotes:
                del cls._remotes[name]
                return True
            return False

        cls._load_patcher = patch.object(remote_mod, "load_hosts", _fake_load_hosts)
        cls._add_patcher = patch.object(remote_mod, "add_host", _fake_add_host)
        cls._remove_patcher = patch.object(remote_mod, "remove_host", _fake_remove_host)
        cls._load_patcher.start()
        cls._add_patcher.start()
        cls._remove_patcher.start()

        # Start a real HTTP server on a random port.
        cls.port = _free_port()
        cls.server = ThreadingHTTPServer(("127.0.0.1", cls.port), webui.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls._conn_patcher.stop()
        cls._settings_conn_patcher.stop()
        cls._config_patcher.stop()
        cls._detectors_patcher.stop()
        cls._load_patcher.stop()
        cls._add_patcher.stop()
        cls._remove_patcher.stop()
        shutil.rmtree(_tmpdir, ignore_errors=True)

    def setUp(self):
        # Reset all shared state before each test.
        self._remotes.clear()
        _config_path.write_text(
            json.dumps({"model": {"provider": "null", "model": "", "url": "", "timeout_s": 60, "max_input_chars": 12000, "enabled": False}})
        )
        _detectors_path.write_text(json.dumps([]))

    # ------------------------------------------------------------------
    # HTTP helper — returns (status, raw_body_string)
    # ------------------------------------------------------------------
    def _request(self, method, path, body=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def _request_json(self, method, path, body=None):
        """Helper for JSON endpoints: returns (status, parsed_dict)."""
        status, body = self._request(method, path, body)
        return status, json.loads(body)

    # ------------------------------------------------------------------
    # Remotes
    # ------------------------------------------------------------------
    def test_get_remotes_empty(self):
        status, data = self._request_json("GET", "/api/remotes")
        self.assertEqual(status, 200)
        self.assertEqual(data, [])

    def test_add_remote(self):
        status, data = self._request_json("POST", "/api/remotes", {
            "name": "testbox",
            "host": "192.168.1.50",
            "user": "admin",
            "port": 22,
        })
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

        status, data = self._request_json("GET", "/api/remotes")
        self.assertEqual(status, 200)
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["name"], "testbox")
        self.assertEqual(data[0]["host"], "192.168.1.50")
        self.assertEqual(data[0]["user"], "admin")
        self.assertEqual(data[0]["port"], 22)

    def test_add_remote_duplicate(self):
        self._request_json("POST", "/api/remotes", {"name": "dup", "host": "10.0.0.1"})
        status, data = self._request_json("POST", "/api/remotes", {"name": "dup", "host": "10.0.0.2"})
        self.assertEqual(status, 200)
        self.assertIn("error", data)

    def test_delete_remote_by_body(self):
        self._request_json("POST", "/api/remotes", {"name": "gone", "host": "10.0.0.1"})
        status, data = self._request_json("DELETE", "/api/remotes", {"name": "gone"})
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

        status, data = self._request_json("GET", "/api/remotes")
        self.assertEqual(status, 200)
        self.assertEqual(len(data), 0)

    def test_delete_remote_by_path(self):
        self._request_json("POST", "/api/remotes", {"name": "by-path", "host": "10.0.0.2"})
        status, data = self._request_json("DELETE", "/api/remotes/by-path")
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

        status, data = self._request_json("GET", "/api/remotes")
        self.assertEqual(status, 200)
        self.assertEqual(len(data), 0)

    def test_delete_nonexistent_remote(self):
        status, data = self._request_json("DELETE", "/api/remotes/nope", {"name": "nope"})
        self.assertEqual(status, 200)
        self.assertFalse(data.get("ok"))

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------
    def test_get_config(self):
        status, data = self._request_json("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertIn("model", data)
        self.assertEqual(data["model"]["provider"], "null")

    def test_put_config(self):
        status, data = self._request_json("PUT", "/api/config", {
            "patch": {"model": {"provider": "ollama", "model": "llama3.2:3b", "url": "http://127.0.0.1:11434"}}
        })
        self.assertEqual(status, 200)
        self.assertEqual(data["model"]["provider"], "ollama")
        self.assertEqual(data["model"]["model"], "llama3.2:3b")

        # Verify persistence.
        status, data = self._request_json("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(data["model"]["provider"], "ollama")
        self.assertEqual(data["model"]["url"], "http://127.0.0.1:11434")

    # ------------------------------------------------------------------
    # Detectors
    # ------------------------------------------------------------------
    def test_get_detectors(self):
        status, data = self._request_json("GET", "/api/detectors")
        self.assertEqual(status, 200)
        self.assertIn("rules", data)
        self.assertIsInstance(data["rules"], list)

    def test_put_detector(self):
        # Add a rule via the existing POST route first.
        self._request_json("POST", "/api/settings/detectors/add", {
            "rule": {
                "name": "my-rule",
                "severity": "high",
                "match": r"\bsudo\b",
                "enabled": True,
            }
        })

        # Update it via PUT /api/detectors.
        status, data = self._request_json("PUT", "/api/detectors", {
            "name": "my-rule",
            "patch": {"severity": "critical", "enabled": False}
        })
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

        # Verify.
        status, data = self._request_json("GET", "/api/detectors")
        self.assertEqual(status, 200)
        rule = next(r for r in data["rules"] if r["name"] == "my-rule")
        self.assertEqual(rule["severity"], "critical")
        self.assertFalse(rule["enabled"])

    def test_put_detector_not_found(self):
        status, data = self._request_json("PUT", "/api/detectors", {
            "name": "no-such-rule",
            "patch": {"severity": "critical"}
        })
        self.assertEqual(status, 200)
        self.assertIn("error", data)

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    def test_job_status(self):
        status, data = self._request_json("POST", "/api/actions/detect")
        self.assertEqual(status, 200)
        self.assertIn("job_id", data)
        jid = data["job_id"]

        # Poll until done.
        job = None
        for _ in range(50):
            status, job = self._request_json("GET", f"/api/jobs/{jid}")
            self.assertEqual(status, 200)
            if job.get("status") == "done":
                break
            time.sleep(0.1)
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], "done")

    def test_job_status_unknown(self):
        status, data = self._request_json("GET", "/api/jobs/does-not-exist")
        self.assertEqual(status, 200)
        self.assertIn("error", data)

    # ------------------------------------------------------------------
    # Alerts — workflow (Phase 2)
    # ------------------------------------------------------------------
    def test_alert_ack(self):
        status, data = self._request_json("POST", "/api/alerts/ack", {"id": "alert-1"})
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

    def test_alert_snooze(self):
        status, data = self._request_json("POST", "/api/alerts/snooze", {"id": "alert-1", "minutes": 60})
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

    def test_alert_resolve(self):
        status, data = self._request_json("POST", "/api/alerts/resolve", {"id": "alert-1"})
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

    def test_alert_bulk_ack(self):
        status, data = self._request_json("POST", "/api/alerts/bulk-ack", {"ids": ["a1", "a2", "a3"]})
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))
        self.assertEqual(data.get("count"), 3)

    def test_alert_bulk_resolve(self):
        status, data = self._request_json("POST", "/api/alerts/bulk-resolve", {"ids": ["a1", "a2"]})
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))
        self.assertEqual(data.get("count"), 2)

    # ------------------------------------------------------------------
    # Reports — raw body string assertions
    # ------------------------------------------------------------------
    def test_report_html(self):
        status, body = self._request("GET", "/api/report?format=html&days=7")
        self.assertEqual(status, 200)
        self.assertIn("Retrace Report", body)
        self.assertIn("last 7 days", body)

    def test_report_csv(self):
        status, body = self._request("GET", "/api/report?format=csv&days=30")
        self.assertEqual(status, 200)
        self.assertIn("timestamp", body)
        self.assertIn("source", body)
        self.assertIn("command", body)

    def test_report_json(self):
        status, body = self._request("GET", "/api/report?format=json&days=90")
        self.assertEqual(status, 200)
        parsed = json.loads(body)
        self.assertIn("overview", parsed)
        self.assertIn("generated_at", parsed)

    def test_report_default_format_is_html(self):
        status, body = self._request("GET", "/api/report?days=7")
        self.assertEqual(status, 200)
        self.assertIn("Retrace Report", body)

    def test_report_invalid_format_defaults_to_html(self):
        status, body = self._request("GET", "/api/report?format=bogus&days=7")
        self.assertEqual(status, 200)
        self.assertIn("Retrace Report", body)

    # ------------------------------------------------------------------
    # Report UI data contract (feeds the Report tab stats + preview)
    # ------------------------------------------------------------------
    def test_report_ui_overview_shape(self):
        status, data = self._request_json("GET", "/api/report?format=json&days=7")
        self.assertEqual(status, 200)
        o = data["overview"]
        for key in ("total", "hosts", "sessions", "alerts_open", "failures", "by_source", "by_shell"):
            self.assertIn(key, o, f"overview missing key: {key}")
        self.assertIsInstance(o["by_source"], dict)
        self.assertIsInstance(o["by_shell"], dict)

    def test_report_ui_top_commands_shape(self):
        status, data = self._request_json("GET", "/api/report?format=json&days=30")
        self.assertEqual(status, 200)
        top = data["top_commands"]
        self.assertIsInstance(top, list)
        for item in top:
            self.assertIn("command", item)
            self.assertIn("count", item)
            self.assertIsInstance(item["count"], int)

    def test_report_ui_empty_db_zero_shapes(self):
        # Fresh in-memory DB has no rows — report must still return zeroed shapes.
        status, data = self._request_json("GET", "/api/report?format=json&days=7")
        self.assertEqual(status, 200)
        o = data["overview"]
        self.assertEqual(o["total"], 0)
        self.assertEqual(o["failures"], 0)
        self.assertEqual(len(data["series"]), 8)  # zero-filled 7 days + today
        self.assertEqual(data["top_commands"], [])
        self.assertEqual(data["usage"]["items"], [])

    # ------------------------------------------------------------------
    # 404
    # ------------------------------------------------------------------
    def test_unknown_route_404(self):
        status, body = self._request("GET", "/api/nonexistent")
        self.assertEqual(status, 404)
        self.assertIn("error", body)


if __name__ == "__main__":
    unittest.main()
    # ------------------------------------------------------------------
    # Settings — config
    # ------------------------------------------------------------------
    def test_settings_get_config(self):
        status, data = self._request_json("GET", "/api/settings/config")
        self.assertEqual(status, 200)
        self.assertIn("model", data)
        self.assertEqual(data["model"]["provider"], "null")

    def test_settings_post_config(self):
        status, data = self._request_json("POST", "/api/settings/config", {
            "patch": {"model": {"provider": "ollama", "model": "llama3.2:3b", "url": "http://127.0.0.1:11434"}}
        })
        self.assertEqual(status, 200)
        self.assertEqual(data["model"]["provider"], "ollama")
        self.assertEqual(data["model"]["model"], "llama3.2:3b")

        # Verify persistence through the settings path too.
        status, data = self._request_json("GET", "/api/settings/config")
        self.assertEqual(status, 200)
        self.assertEqual(data["model"]["provider"], "ollama")

    def test_settings_config_reset(self):
        # First change something.
        self._request_json("POST", "/api/settings/config", {
            "patch": {"model": {"provider": "ollama", "model": "llama3.2:3b"}}
        })
        # Now reset.
        status, data = self._request_json("POST", "/api/settings/config/reset")
        self.assertEqual(status, 200)
        self.assertEqual(data["model"]["provider"], "null")
        self.assertEqual(data["model"]["model"], "")

    # ------------------------------------------------------------------
    # Settings — detectors
    # ------------------------------------------------------------------
    def test_settings_get_detectors(self):
        status, data = self._request_json("GET", "/api/settings/detectors")
        self.assertEqual(status, 200)
        self.assertIn("rules", data)
        self.assertIsInstance(data["rules"], list)

    def test_settings_detectors_add(self):
        status, data = self._request_json("POST", "/api/settings/detectors/add", {
            "rule": {
                "name": "ui-rule",
                "severity": "high",
                "match": r"\bsudo\b",
                "enabled": True,
            }
        })
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

        status, data = self._request_json("GET", "/api/settings/detectors")
        self.assertEqual(status, 200)
        names = [r["name"] for r in data["rules"]]
        self.assertIn("ui-rule", names)

    def test_settings_detectors_add_duplicate(self):
        self._request_json("POST", "/api/settings/detectors/add", {
            "rule": {"name": "dup-rule", "severity": "info", "match": "foo", "enabled": True}
        })
        status, data = self._request_json("POST", "/api/settings/detectors/add", {
            "rule": {"name": "dup-rule", "severity": "info", "match": "bar", "enabled": True}
        })
        self.assertEqual(status, 200)
        self.assertIn("error", data)

    def test_settings_detectors_update(self):
        self._request_json("POST", "/api/settings/detectors/add", {
            "rule": {"name": "upd-rule", "severity": "info", "match": "foo", "enabled": True}
        })
        status, data = self._request_json("POST", "/api/settings/detectors/update", {
            "name": "upd-rule",
            "patch": {"severity": "critical", "enabled": False}
        })
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

        status, data = self._request_json("GET", "/api/settings/detectors")
        self.assertEqual(status, 200)
        rule = next(r for r in data["rules"] if r["name"] == "upd-rule")
        self.assertEqual(rule["severity"], "critical")
        self.assertFalse(rule["enabled"])

    def test_settings_detectors_update_not_found(self):
        status, data = self._request_json("POST", "/api/settings/detectors/update", {
            "name": "no-such",
            "patch": {"severity": "critical"}
        })
        self.assertEqual(status, 200)
        self.assertIn("error", data)

    def test_settings_detectors_delete(self):
        self._request_json("POST", "/api/settings/detectors/add", {
            "rule": {"name": "del-rule", "severity": "info", "match": "foo", "enabled": True}
        })
        status, data = self._request_json("POST", "/api/settings/detectors/delete", {
            "name": "del-rule"
        })
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

        status, data = self._request_json("GET", "/api/settings/detectors")
        names = [r["name"] for r in data["rules"]]
        self.assertNotIn("del-rule", names)

    def test_settings_detectors_test(self):
        status, data = self._request_json("POST", "/api/settings/detectors/test", {
            "match": r"\bsudo\b",
            "sample": "sudo apt update"
        })
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))
        self.assertTrue(data.get("match"))

        status, data = self._request_json("POST", "/api/settings/detectors/test", {
            "match": r"\bsudo\b",
            "sample": "ls -la"
        })
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))
        self.assertFalse(data.get("match"))

    # ------------------------------------------------------------------
    # Settings — remotes
    # ------------------------------------------------------------------
    def test_settings_get_remotes(self):
        status, data = self._request_json("GET", "/api/settings/remotes")
        self.assertEqual(status, 200)
        self.assertIn("hosts", data)
        self.assertEqual(data["hosts"], [])

    def test_settings_remotes_add(self):
        status, data = self._request_json("POST", "/api/settings/remotes/add", {
            "name": "box1",
            "host": "192.168.1.10",
            "user": "admin",
            "port": 22,
        })
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

        status, data = self._request_json("GET", "/api/settings/remotes")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["hosts"]), 1)
        self.assertEqual(data["hosts"][0]["name"], "box1")
        self.assertEqual(data["hosts"][0]["host"], "192.168.1.10")

    def test_settings_remotes_remove(self):
        self._request_json("POST", "/api/settings/remotes/add", {
            "name": "bye", "host": "10.0.0.1"
        })
        status, data = self._request_json("POST", "/api/settings/remotes/remove", {
            "name": "bye"
        })
        self.assertEqual(status, 200)
        self.assertTrue(data.get("ok"))

        status, data = self._request_json("GET", "/api/settings/remotes")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["hosts"]), 0)
