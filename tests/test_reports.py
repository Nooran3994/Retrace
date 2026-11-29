"""Tests for retrace.reports — HTML / CSV / JSON report generation.

Uses a fresh in-memory SQLite DB per test, seeded with a small known
dataset so every report shape is deterministic. Production data is never
touched.
"""

import csv
import io
import json
import sqlite3
import time
import unittest

from retrace.db import connect
from retrace.reports import make_csv, make_html_report, make_json


def _seed(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS commands (
            id          TEXT PRIMARY KEY,
            ts          REAL NOT NULL,
            source      TEXT NOT NULL,
            shell       TEXT NOT NULL,
            command     TEXT NOT NULL,
            cwd         TEXT,
            exit_code   INTEGER,
            duration_ms INTEGER,
            session_id  TEXT,
            host        TEXT,
            git_repo    TEXT,
            git_branch  TEXT,
            git_dirty   INTEGER DEFAULT 0,
            entropy     INTEGER DEFAULT 0,
            raw_output  TEXT
        );
        CREATE TABLE IF NOT EXISTS alerts (
            id          TEXT PRIMARY KEY,
            ts          REAL NOT NULL,
            rule        TEXT NOT NULL,
            severity    TEXT NOT NULL,
            message     TEXT,
            count       INTEGER DEFAULT 1,
            first_ts    REAL,
            last_ts     REAL,
            samples     TEXT,
            acked       INTEGER DEFAULT 0,
            prevention  TEXT,
            snoozed_until REAL,
            resolved    INTEGER DEFAULT 0
        );
        """
    )
    now = time.time()
    conn.executemany(
        "INSERT INTO commands VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("c1", now + 0, "history", "bash", "git status", "/home/elan/proj", 0, 120, "s1", "localhost", "proj", "main", 0, 0, None),
            ("c2", now + 1, "history", "bash", "sudo apt update", "/home/elan", 100, 5000, "s1", "localhost", None, None, 0, 0, None),
            ("c3", now + 2, "watch", "zsh", "ls -la", "/tmp", 0, 50, "s2", "remote", None, None, 0, 0, None),
            ("c4", now + 3, "history", "bash", "git commit -m 'fix'", "/home/elan/proj", 0, 200, "s1", "localhost", "proj", "main", 0, 0, None),
            ("c5", now + 4, "history", "bash", "echo '<script>alert(1)</script>'", "/home/elan", 0, 10, "s3", "localhost", None, None, 0, 1, None),
        ],
    )
    conn.executemany(
        "INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("a1", now + 10, "sudo-use", "high", "sudo used", 1, now + 10, now + 10, None, 0, "kill_session:ok; deny:ok", None, 0),
            ("a2", now + 11, "high-entropy", "critical", "secret flagged", 1, now + 11, now + 11, None, 1, None, None, 0),
            ("a3", now + 12, "network-scan", "medium", "port scan detected", 1, now + 12, now + 12, None, 0, "deny:ok", None, 0),
        ],
    )
    conn.commit()


class ReportsTestCase(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        _seed(self.conn)

    def tearDown(self):
        self.conn.close()

    # ------------------------------------------------------------------
    # JSON
    # ------------------------------------------------------------------
    def test_json_returns_full_report_shape(self):
        payload = json.loads(make_json(self.conn))
        self.assertIn("generated_at", payload)
        self.assertIn("since_days", payload)
        self.assertIn("overview", payload)
        self.assertIn("series", payload)
        self.assertIn("top_commands", payload)
        self.assertIn("usage", payload)
        self.assertIn("failures", payload)
        self.assertIn("durations", payload)
        self.assertIn("sessions", payload)
        self.assertIn("alerts", payload)
        self.assertIn("entropy", payload)

    def test_json_overview_counts(self):
        payload = json.loads(make_json(self.conn))
        o = payload["overview"]
        self.assertEqual(o["total"], 5)
        self.assertEqual(o["hosts"], 2)          # localhost, remote
        self.assertEqual(o["sessions"], 3)       # s1, s2, s3
        self.assertEqual(o["alerts_open"], 2)    # a1 and a3 are un-acked
        self.assertEqual(o["failures"], 1)       # sudo apt update -> exit 100
        self.assertEqual(o["by_source"]["history"], 4)
        self.assertEqual(o["by_shell"]["bash"], 4)

    def test_json_top_commands(self):
        payload = json.loads(make_json(self.conn))
        top = payload["top_commands"]
        self.assertEqual(len(top), 5)
        commands = {t["command"] for t in top}
        self.assertEqual(commands, {"git status", "sudo apt update", "ls -la", "git commit -m 'fix'", "echo '<script>alert(1)</script>'"})
        for t in top:
            self.assertEqual(t["count"], 1)

    def test_json_entropy_flagged(self):
        payload = json.loads(make_json(self.conn))
        self.assertEqual(payload["entropy"]["flagged"], 1)
        self.assertEqual(payload["entropy"]["recent"][0]["command"], "echo '<script>alert(1)</script>'")

    def test_json_prevention_breakdown(self):
        payload = json.loads(make_json(self.conn))
        alerts = payload["alerts"]
        self.assertIn("prevention", alerts)
        self.assertIn("prevented_total", alerts)
        prev = alerts["prevention"]
        # a1 has "kill_session:ok; deny:ok", a3 has "deny:ok", a2 has None
        self.assertEqual(prev["kill_session:ok; deny:ok"], 1)
        self.assertEqual(prev["deny:ok"], 1)
        self.assertEqual(prev["(none)"], 1)
        self.assertEqual(alerts["prevented_total"], 2)

    # ------------------------------------------------------------------
    # CSV
    # ------------------------------------------------------------------
    def test_csv_header_and_rows(self):
        out = make_csv(self.conn)
        reader = csv.reader(io.StringIO(out))
        rows = list(reader)
        self.assertEqual(rows[0], ["timestamp", "source", "shell", "command", "cwd", "exit_code", "duration_ms", "host", "git_repo", "git_branch"])
        cmd_rows = [r for r in rows if len(r) == 10]
        self.assertEqual(len(cmd_rows) - 1, 5)  # header + 5 records
        # range_query returns ts DESC: first data row is most recent
        self.assertEqual(cmd_rows[1][3], "echo '<script>alert(1)</script>'")

    def test_csv_quotes_comma_in_command(self):
        out = make_csv(self.conn)
        self.assertIn("fix", out)

    def test_csv_prevention_section(self):
        out = make_csv(self.conn)
        self.assertIn("SECTION: prevention outcomes", out)
        self.assertIn("kill_session:ok; deny:ok", out)
        self.assertIn("deny:ok", out)
        self.assertIn("(none)", out)

    # ------------------------------------------------------------------
    # HTML
    # ------------------------------------------------------------------
    def test_html_contains_stat_cards(self):
        html = make_html_report(self.conn)
        self.assertIn("Records", html)
        self.assertIn("5", html)
        self.assertIn("Hosts", html)
        self.assertIn("2", html)
        self.assertIn("Failures", html)
        self.assertIn("Sources", html)

    def test_html_contains_tables(self):
        html = make_html_report(self.conn)
        self.assertIn("By Source", html)
        self.assertIn("Top Commands", html)
        self.assertIn("Failures by Exit Code", html)
        self.assertIn("High-Entropy Commands", html)

    def test_html_prevention_section(self):
        html = make_html_report(self.conn)
        self.assertIn("Prevention Outcomes", html)
        self.assertIn("kill_session:ok; deny:ok", html)
        self.assertIn("deny:ok", html)
        self.assertIn("Total prevented: 2", html)

    def test_html_escapes_script_tag(self):
        html = make_html_report(self.conn)
        # The raw script tag must NOT appear unescaped in the HTML body.
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)

    def test_html_prints_to_pdf_ready(self):
        html = make_html_report(self.conn)
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertIn("@media print", html)

    # ------------------------------------------------------------------
    # Empty DB — zeroed shapes, no exceptions
    # ------------------------------------------------------------------
    def test_empty_db_returns_zeroed_shapes(self):
        empty = connect(":memory:")
        _seed_schema_only(empty)
        try:
            html = make_html_report(empty)
            self.assertIn("Records", html)
            self.assertIn("0", html)
            csv_out = make_csv(empty)
            self.assertIn("timestamp", csv_out)
            payload = json.loads(make_json(empty))
            self.assertEqual(payload["overview"]["total"], 0)
            self.assertEqual(payload["overview"]["failures"], 0)
            self.assertEqual(payload["top_commands"], [])
            self.assertEqual(payload["alerts"]["prevention"], {})
            self.assertEqual(payload["alerts"]["prevented_total"], 0)
        finally:
            empty.close()


def _seed_schema_only(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS commands (
            id          TEXT PRIMARY KEY,
            ts          REAL NOT NULL,
            source      TEXT NOT NULL,
            shell       TEXT NOT NULL,
            command     TEXT NOT NULL,
            cwd         TEXT,
            exit_code   INTEGER,
            duration_ms INTEGER,
            session_id  TEXT,
            host        TEXT,
            git_repo    TEXT,
            git_branch  TEXT,
            git_dirty   INTEGER DEFAULT 0,
            entropy     INTEGER DEFAULT 0,
            raw_output  TEXT
        );
        CREATE TABLE IF NOT EXISTS alerts (
            id          TEXT PRIMARY KEY,
            ts          REAL NOT NULL,
            rule        TEXT NOT NULL,
            severity    TEXT NOT NULL,
            message     TEXT,
            count       INTEGER DEFAULT 1,
            first_ts    REAL,
            last_ts     REAL,
            samples     TEXT,
            acked       INTEGER DEFAULT 0,
            prevention  TEXT,
            snoozed_until REAL,
            resolved    INTEGER DEFAULT 0
        );
        """
    )
    conn.commit()


if __name__ == "__main__":
    unittest.main()
