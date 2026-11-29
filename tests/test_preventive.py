"""Tests for preventive.py — PreventiveAction interface and backends."""

from __future__ import annotations

import signal
from unittest.mock import MagicMock, patch

import pytest

from retrace.preventive import (
    DetectionEvent,
    PreventiveManager,
    PreventionResult,
    SELinuxBackend,
    NoOpBackend,
    Severity,
    Verdict,
)


def _event(
    command: str = "rm -rf /",
    severity: Severity = Severity.CRITICAL,
    pid: int | None = 1234,
) -> DetectionEvent:
    return DetectionEvent(
        command=command,
        verdict=Verdict.BLOCK,
        severity=severity,
        rule_id="destructive-command",
        confidence=0.99,
        timestamp="2026-01-01T00:00:00Z",
        pid=pid,
    )


def test_noop_backend_deny():
    backend = NoOpBackend()
    assert backend.is_available() is True
    result = backend.deny(_event())
    assert result.success is True
    assert result.action == "deny"
    assert result.backend == "noop"


def test_manager_routes_critical_to_deny_first():
    noop = NoOpBackend()
    manager = PreventiveManager(
        backends={"noop": noop},
        severity_map={"critical": ["deny", "kill_session"]},
    )
    results = manager.enforce(_event(severity=Severity.CRITICAL))
    assert len(results) == 2
    assert results[0].success is True
    assert results[0].action == "deny"
    assert results[1].action == "kill_session"


def test_manager_stops_after_failed_deny():
    failing = MagicMock()
    failing.name = "failing"
    failing.is_available.return_value = True
    failing.deny.return_value = PreventionResult("deny", False, "boom", "failing")
    failing.kill_session.return_value = PreventionResult("kill_session", True, "killed", "failing")
    manager = PreventiveManager(
        backends={"failing": failing},
        severity_map={"critical": ["deny", "kill_session"]},
    )
    results = manager.enforce(_event(severity=Severity.CRITICAL))
    assert len(results) == 1  # stops after failed deny
    assert results[0].action == "deny"
    assert results[0].success is False


@patch("retrace.preventive.shutil.which", return_value="/usr/bin/chcon")
@patch("retrace.preventive.subprocess.run")
@patch("retrace.preventive.os.path.exists", return_value=True)
def test_selinux_deny_labels_binary(mock_exists, mock_run, mock_which):
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
    backend = SELinuxBackend()
    assert backend.is_available() is True
    result = backend.deny(_event(command="/usr/bin/rm -rf /"))
    assert result.success is True
    assert "chcon" in str(mock_run.call_args)


@patch("retrace.preventive.shutil.which", return_value=None)
def test_selinux_not_available_without_chcon(mock_which):
    backend = SELinuxBackend()
    assert backend.is_available() is False


@patch("retrace.preventive.os.killpg")
def test_selinux_kill_session(mock_killpg):
    backend = SELinuxBackend()
    result = backend.kill_session(_event(pid=5678))
    assert result.success is True
    mock_killpg.assert_called_once_with(5678, signal.SIGTERM)
