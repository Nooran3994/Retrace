"""Pre-execution interception hook for Retrace.

Sits between the shell and process spawn, capturing every command before it
executes, routing detections through the PreventiveManager, and returning an
allow/block/quarantine verdict to the shell wrapper. Every decision is logged
to the append-only audit trail so blocked commands are still preserved for
forensics — the detective path is never bypassed.

Design rules:
  - Pure logic: no HTTP, no shell imports. webui.py or a shell wrapper calls it.
  - Never blocks the detective path: even if prevention fails, the command
    is still recorded in the audit trail.
  - Degrades gracefully: if the preventive manager is unavailable, commands
    are allowed through (fail-open) but still logged.
"""

from __future__ import annotations

import shlex
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .db import connect, default_db_path, insert_command
from .detectors import detect
from .preventive import (
    DetectionEvent,
    PreventiveManager,
    PreventionResult,
    Severity,
    Verdict,
)


class InterceptVerdict(Enum):
    ALLOW = "allow"
    BLOCK = "block"
    QUARANTINE = "quarantine"


@dataclass
class InterceptResult:
    verdict: InterceptVerdict
    command: str
    rule_id: str | None = None
    severity: str | None = None
    confidence: float = 0.0
    preventions: list[dict[str, Any]] = field(default_factory=list)
    audit_id: str | None = None
    detail: str = ""


class CommandInterceptor:
    """Pre-execution interceptor.

    Wiring: the shell wrapper (bash/zsh preexec, PowerShell profile, or
    retrace's own PTY proxy) calls `intercept(command)` before spawning the
    process. Based on the returned verdict, the wrapper either executes,
    blocks, or quarantines the command.
    """

    def __init__(
        self,
        db_path: Path | None = None,
        manager: PreventiveManager | None = None,
        fail_open: bool = True,
    ):
        self.db_path = db_path or default_db_path()
        self.manager = manager
        self.fail_open = fail_open

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def intercept(
        self,
        command: str,
        pid: int | None = None,
        cwd: str | None = None,
        user: str | None = None,
    ) -> InterceptResult:
        """Run a command through detection + prevention and return a verdict.

        Steps:
          1. Persist the command to the audit trail (detective path).
          2. Run detectors over the command.
          3. If any detection fires, route to PreventiveManager.
          4. Return ALLOW / BLOCK / QUARANTINE.
        """
        # Step 1: always record — detective path is sacred.
        audit_id = self._record_command(command, cwd=cwd)

        # Step 2: detect.
        alerts = self._detect(command)
        if not alerts:
            return InterceptResult(
                verdict=InterceptVerdict.ALLOW,
                command=command,
                audit_id=audit_id,
                detail="no detection fired",
            )

        # Step 3: prevent.
        top = alerts[0]  # highest severity, already sorted by evaluate()
        severity_name = top.get("severity", "medium")
        try:
            severity = Severity[severity_name.upper()]
        except (KeyError, AttributeError):
            severity = Severity.MEDIUM

        rule_id = top.get("rule", "unknown")
        confidence = float(top.get("confidence", 0.0))

        preventions: list[dict[str, Any]] = []
        if self.manager is not None:
            event = DetectionEvent(
                command=command,
                verdict=Verdict.BLOCK,
                severity=severity,
                rule_id=rule_id,
                confidence=confidence,
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                pid=pid,
                metadata={"cwd": cwd, "user": user, "samples": top.get("samples", [])},
            )
            try:
                results = self.manager.enforce(event)
            except Exception:
                # Prevention blew up — detective path stays sacred.
                results = []
            preventions = [
                {
                    "action": r.action,
                    "success": r.success,
                    "detail": r.detail,
                    "backend": r.backend,
                }
                for r in results
            ]

        # Step 4: verdict.
        if self.manager is None:
            verdict = InterceptVerdict.ALLOW
            detail = "no prevention manager configured"
        elif any(p["success"] for p in preventions):
            verdict = InterceptVerdict.BLOCK
            detail = "blocked by preventive action"
        elif severity in (Severity.CRITICAL, Severity.HIGH):
            verdict = InterceptVerdict.QUARANTINE
            detail = "quarantined — high severity, no successful prevention"
        else:
            verdict = InterceptVerdict.ALLOW
            detail = f"detected ({rule_id}) but below prevention threshold"

        return InterceptResult(
            verdict=verdict,
            command=command,
            rule_id=rule_id,
            severity=severity.name.lower(),
            confidence=confidence,
            preventions=preventions,
            audit_id=audit_id,
            detail=detail,
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _record_command(
        self,
        command: str,
        cwd: str | None = None,
    ) -> str:
        """Insert into the commands table (append-only audit trail).

        Returns the row id (TEXT UUID) so callers can reference it.
        """
        conn = connect(self.db_path)
        try:
            row_id = insert_command(
                conn,
                command=command,
                source="intercepted",
                shell="shell",
                cwd=cwd,
            )
            conn.commit()
            return row_id
        finally:
            conn.close()

    def _detect(self, command: str) -> list[dict[str, Any]]:
        """Run detectors over a single command by inserting it into a
        scratch in-memory DB and calling detect()."""
        import sqlite3

        scratch = sqlite3.connect(":memory:")
        try:
            scratch.executescript(
                """
                CREATE TABLE IF NOT EXISTS commands (
                    id          TEXT PRIMARY KEY,
                    ts          REAL NOT NULL,
                    source      TEXT NOT NULL,
                    shell       TEXT NOT NULL,
                    command     TEXT NOT NULL,
                    cwd         TEXT,
                    pid         INTEGER,
                    user        TEXT,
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
                """
            )
            scratch.execute(
                "INSERT INTO commands "
                "(id, ts, command, duration_ms, source, shell, pid, cwd, user) "
                "VALUES (?, ?, ?, 0, 'intercepted', 'shell', NULL, NULL, NULL)",
                ("scratch-" + str(time.time()), time.time(), command),
            )
            scratch.commit()
            return detect(scratch, since_minutes=60, limit=100)
        finally:
            scratch.close()


# ------------------------------------------------------------------
# Convenience wrapper for shell wrappers (bash preexec, etc.)
# ------------------------------------------------------------------


def quick_intercept(
    command: str,
    pid: int | None = None,
    cwd: str | None = None,
    user: str | None = None,
) -> InterceptResult:
    """One-shot interception with a fresh manager. Useful for testing or
    ad-hoc shell hooks."""
    from .preventive import SELinuxBackend

    backend = SELinuxBackend()
    manager = PreventiveManager(
        backends={"selinux": backend} if backend.is_available() else {},
        severity_map={
            "critical": ["kill_session", "block_egress", "deny"],
            "high": ["quarantine", "deny"],
            "medium": ["deny"],
        },
    )
    interceptor = CommandInterceptor(manager=manager)
    return interceptor.intercept(command, pid=pid, cwd=cwd, user=user)
