"""Real-time alerting and feedback loop for Retrace Phase 4.

Components:
- AlertChannel: abstract notification channel
- ConsoleChannel / LogChannel: built-in channels
- AlertManager: routes detections to channels, persists history, consults allowlist
- Allowlist: false-positive allowlist with optional TTL (one-click allowlist)
- weekly_review(): 7-day alert summary for rule-tuning cadence
"""

from __future__ import annotations

import logging
import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional

logger = logging.getLogger("retrace.alerts")

ALLOWLIST_DB = Path.home() / ".config" / "retrace" / "allowlist.db"
ALERTS_DB = Path.home() / ".config" / "retrace" / "alerts.db"


@dataclass
class AlertRecord:
    timestamp: str
    rule_id: str
    severity: str
    message: str
    command: str
    pid: Optional[int] = None
    cwd: Optional[str] = None
    user: Optional[str] = None
    prevented: bool = False
    prevention_action: Optional[str] = None
    allowlisted: bool = False


class AlertChannel(ABC):
    @abstractmethod
    def send(self, alert: AlertRecord) -> None:
        raise NotImplementedError


class ConsoleChannel(AlertChannel):
    def send(self, alert: AlertRecord) -> None:
        print(
            f"[ALERT] {alert.severity.upper()} {alert.rule_id}: {alert.message} "
            f"(cmd: {alert.command[:60]})"
        )


class LogChannel(AlertChannel):
    def send(self, alert: AlertRecord) -> None:
        logger.warning(
            "ALERT %s %s %s | cmd=%s | prevented=%s",
            alert.severity,
            alert.rule_id,
            alert.message,
            alert.command,
            alert.prevented,
        )


class Allowlist:
    """False-positive allowlist. One add = one-click allowlist for a rule+pattern."""

    def __init__(self, db_path: Path = ALLOWLIST_DB) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS allowlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_id TEXT NOT NULL,
                    pattern TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    active INTEGER DEFAULT 1
                )
                """
            )
            conn.commit()

    def is_allowlisted(self, rule_id: str, command: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM allowlist
                WHERE active = 1
                  AND rule_id = ?
                  AND (? LIKE pattern OR pattern LIKE ?)
                  AND (expires_at IS NULL OR expires_at > ?)
                LIMIT 1
                """,
                (rule_id, command, command, now),
            ).fetchone()
        return row is not None

    def add(
        self,
        rule_id: str,
        pattern: str,
        reason: str,
        ttl_days: Optional[int] = None,
    ) -> int:
        now = datetime.now(timezone.utc).isoformat()
        expires: Optional[str] = None
        if ttl_days is not None:
            expires = (
                datetime.now(timezone.utc) + timedelta(days=ttl_days)
            ).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                """
                INSERT INTO allowlist (rule_id, pattern, reason, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (rule_id, pattern, reason, now, expires),
            )
            conn.commit()
            return int(cur.lastrowid)

    def remove(self, allowlist_id: int) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "UPDATE allowlist SET active = 0 WHERE id = ?", (allowlist_id,)
            )
            conn.commit()
            return cur.rowcount > 0

    def list_active(self) -> List[dict]:
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT id, rule_id, pattern, reason, created_at, expires_at
                FROM allowlist
                WHERE active = 1
                ORDER BY created_at DESC
                """
            ).fetchall()
        return [
            {
                "id": r[0],
                "rule_id": r[1],
                "pattern": r[2],
                "reason": r[3],
                "created_at": r[4],
                "expires_at": r[5],
            }
            for r in rows
        ]


class AlertManager:
    def __init__(
        self,
        channels: Optional[List[AlertChannel]] = None,
        allowlist: Optional[Allowlist] = None,
        preventive_manager: Any = None,
        alerts_db: Path = ALERTS_DB,
    ) -> None:
        self.channels = channels or [ConsoleChannel(), LogChannel()]
        self.allowlist = allowlist or Allowlist()
        self.preventive_manager = preventive_manager
        self.alerts_db = Path(alerts_db)
        self.alerts_db.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self) -> None:
        with sqlite3.connect(self.alerts_db) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    message TEXT NOT NULL,
                    command TEXT NOT NULL,
                    pid INTEGER,
                    cwd TEXT,
                    user TEXT,
                    prevented INTEGER DEFAULT 0,
                    prevention_action TEXT,
                    allowlisted INTEGER DEFAULT 0
                )
                """
            )
            conn.commit()

    def route(
        self,
        detection_event: dict,
        prevented: bool = False,
        prevention_action: Optional[str] = None,
    ) -> AlertRecord:
        now = datetime.now(timezone.utc).isoformat()
        rule_id = detection_event.get("rule_id", "unknown")
        severity = detection_event.get("severity", "medium")
        message = detection_event.get("message", "")
        command = detection_event.get("command", "")
        pid = detection_event.get("pid")
        cwd = detection_event.get("cwd")
        user = detection_event.get("user")

        allowlisted = self.allowlist.is_allowlisted(rule_id, command)

        alert = AlertRecord(
            timestamp=now,
            rule_id=rule_id,
            severity=severity,
            message=message,
            command=command,
            pid=pid,
            cwd=cwd,
            user=user,
            prevented=prevented,
            prevention_action=prevention_action,
            allowlisted=allowlisted,
        )

        # Persist every alert (allowlisted or not) for forensic review.
        with sqlite3.connect(self.alerts_db) as conn:
            conn.execute(
                """
                INSERT INTO alerts
                (timestamp, rule_id, severity, message, command, pid, cwd, user,
                 prevented, prevention_action, allowlisted)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    alert.timestamp,
                    alert.rule_id,
                    alert.severity,
                    alert.message,
                    alert.command,
                    alert.pid,
                    alert.cwd,
                    alert.user,
                    int(alert.prevented),
                    alert.prevention_action,
                    int(alert.allowlisted),
                ),
            )
            conn.commit()

        # Notify channels unless allowlisted (false positive already acknowledged).
        if not allowlisted:
            for ch in self.channels:
                try:
                    ch.send(alert)
                except Exception as exc:  # pragma: no cover - channel faults are non-fatal
                    logger.exception("Alert channel %s failed: %s", type(ch).__name__, exc)

        return alert

    def get_recent(self, hours: int = 24) -> List[dict]:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        with sqlite3.connect(self.alerts_db) as conn:
            rows = conn.execute(
                """
                SELECT id, timestamp, rule_id, severity, message, command,
                       prevented, prevention_action, allowlisted
                FROM alerts
                WHERE timestamp > ?
                ORDER BY timestamp DESC
                """,
                (since,),
            ).fetchall()
        return [
            {
                "id": r[0],
                "timestamp": r[1],
                "rule_id": r[2],
                "severity": r[3],
                "message": r[4],
                "command": r[5],
                "prevented": bool(r[6]),
                "prevention_action": r[7],
                "allowlisted": bool(r[8]),
            }
            for r in rows
        ]

    def weekly_review(self) -> dict:
        """7-day alert summary for the weekly review cadence."""
        since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        with sqlite3.connect(self.alerts_db) as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM alerts WHERE timestamp > ?", (since,)
            ).fetchone()[0]
            prevented = conn.execute(
                "SELECT COUNT(*) FROM alerts WHERE timestamp > ? AND prevented = 1",
                (since,),
            ).fetchone()[0]
            allowlisted = conn.execute(
                "SELECT COUNT(*) FROM alerts WHERE timestamp > ? AND allowlisted = 1",
                (since,),
            ).fetchone()[0]
            by_severity = conn.execute(
                "SELECT severity, COUNT(*) FROM alerts WHERE timestamp > ? GROUP BY severity",
                (since,),
            ).fetchall()
            top_rules = conn.execute(
                """
                SELECT rule_id, COUNT(*) as c
                FROM alerts
                WHERE timestamp > ?
                GROUP BY rule_id
                ORDER BY c DESC
                LIMIT 10
                """,
                (since,),
            ).fetchall()
        return {
            "period_days": 7,
            "total_alerts": total,
            "prevented": prevented,
            "allowlisted": allowlisted,
            "by_severity": {s: c for s, c in by_severity},
            "top_rules": [{"rule_id": r, "count": c} for r, c in top_rules],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }


def quick_alert(
    detection_event: dict,
    prevented: bool = False,
    prevention_action: Optional[str] = None,
) -> AlertRecord:
    """One-shot alert using a default manager (useful for ad-hoc call sites)."""
    manager = AlertManager()
    return manager.route(
        detection_event, prevented=prevented, prevention_action=prevention_action
    )
