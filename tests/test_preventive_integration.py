"""Integration tests for PreventiveManager + SELinuxBackend enforcement flow.

Simulates detections and verifies that enforce() calls the right SELinux
actions in the right order for each severity level.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from retrace.preventive import (
    DetectionEvent,
    PreventiveManager,
    PreventionResult,
    SELinuxBackend,
    Severity,
    Verdict,
)


def _event(
    command: str = "/usr/bin/rm -rf /",
    severity: Severity = Severity.CRITICAL,
    pid: int | None = 9999,
) -> DetectionEvent:
    return DetectionEvent(
        command=command,
        verdict=Verdict.BLOCK,
        severity=severity,
        rule_id="test-rule",
        confidence=0.99,
        timestamp="2026-01-01T00:00:00Z",
        pid=pid,
    )


# ---------------------------------------------------------------------------
# Fixture: SELinux backend available with chcon mocked
# ---------------------------------------------------------------------------


@patch("retrace.preventive.shutil.which", return_value="/usr/bin/chcon")
@patch("retrace.preventive.subprocess.run")
@patch("retrace.preventive.os.path.exists", return_value=True)
@patch("retrace.preventive.os.killpg")
def _selinux_available(mock_killpg, mock_exists, mock_run, mock_which):
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
    mock_killpg.return_value = None
    backend = SELinuxBackend()
    assert backend.is_available() is True
    return backend


# ---------------------------------------------------------------------------
# CRITICAL → kill_session, block_egress, deny
# ---------------------------------------------------------------------------


@patch("retrace.preventive.shutil.which", return_value="/usr/bin/chcon")
@patch("retrace.preventive.subprocess.run")
@patch("retrace.preventive.os.path.exists", return_value=True)
@patch("retrace.preventive.os.killpg")
def test_critical_runs_kill_session_then_block_egress_then_deny(
    mock_killpg, mock_exists, mock_run, mock_which,
):
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
    mock_killpg.return_value = None

    backend = SELinuxBackend()
    manager = PreventiveManager(
        backends={"selinux": backend},
        severity_map={"critical": ["kill_session", "block_egress", "deny"]},
    )
    results = manager.enforce(_event(severity=Severity.CRITICAL))

    assert len(results) == 3
    assert results[0].action == "kill_session"
    assert results[0].success is True
    mock_killpg.assert_called_once_with(9999, __import__("signal").SIGTERM)

    assert results[1].action == "block_egress"
    assert results[1].success is False  # SELinux delegates egress to netfilter

    assert results[2].action == "deny"
    assert results[2].success is True
    assert "chcon" in str(mock_run.call_args)
    assert "etc_t" in str(mock_run.call_args)


# ---------------------------------------------------------------------------
# HIGH → quarantine, deny
# ---------------------------------------------------------------------------


@patch("retrace.preventive.shutil.which", return_value="/usr/bin/chcon")
@patch("retrace.preventive.subprocess.run")
@patch("retrace.preventive.os.path.exists", return_value=True)
def test_high_runs_quarantine_then_deny(mock_exists, mock_run, mock_which):
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    backend = SELinuxBackend()
    manager = PreventiveManager(
        backends={"selinux": backend},
        severity_map={"high": ["quarantine", "deny"]},
    )
    results = manager.enforce(_event(severity=Severity.HIGH))

    assert len(results) == 2
    assert results[0].action == "quarantine"
    assert results[0].success is False  # SELinux delegates quarantine to cgroup

    assert results[1].action == "deny"
    assert results[1].success is True


# ---------------------------------------------------------------------------
# MEDIUM → deny only
# ---------------------------------------------------------------------------


@patch("retrace.preventive.shutil.which", return_value="/usr/bin/chcon")
@patch("retrace.preventive.subprocess.run")
@patch("retrace.preventive.os.path.exists", return_value=True)
def test_medium_runs_deny_only(mock_exists, mock_run, mock_which):
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    backend = SELinuxBackend()
    manager = PreventiveManager(
        backends={"selinux": backend},
        severity_map={"medium": ["deny"]},
    )
    results = manager.enforce(_event(severity=Severity.MEDIUM))

    assert len(results) == 1
    assert results[0].action == "deny"
    assert results[0].success is True


# - INFO and LOW → empty action list, no results
# ---------------------------------------------------------------------------


@patch("retrace.preventive.shutil.which", return_value="/usr/bin/chcon")
@patch("retrace.preventive.subprocess.run")
@patch("retrace.preventive.os.path.exists", return_value=True)
def test_info_and_low_produce_no_actions(mock_exists, mock_run, mock_which):
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    backend = SELinuxBackend()
    manager = PreventiveManager(
        backends={"selinux": backend},
        severity_map={"info": [], "low": []},
    )
    assert manager.enforce(_event(severity=Severity.INFO)) == []
    assert manager.enforce(_event(severity=Severity.LOW)) == []


# ---------------------------------------------------------------------------
# Failed deny stops further actions (deny is the last line of defense)
# ---------------------------------------------------------------------------


@patch("retrace.preventive.shutil.which", return_value="/usr/bin/chcon")
@patch("retrace.preventive.subprocess.run")
@patch("retrace.preventive.os.path.exists", return_value=True)
@patch("retrace.preventive.os.killpg")
@patch.object(SELinuxBackend, "is_available", return_value=True)
def test_failed_deny_stops_further_actions(
    mock_is_available, mock_killpg, mock_exists, mock_run, mock_which,
):
    # First deny fails (chcon returns non-zero)
    mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="Permission denied")
    mock_killpg.return_value = None

    backend = SELinuxBackend()
    manager = PreventiveManager(
        backends={"selinux": backend},
        severity_map={"critical": ["deny", "kill_session"]},
    )
    results = manager.enforce(_event(severity=Severity.CRITICAL))

    assert len(results) == 1  # stops after failed deny
    assert results[0].action == "deny"
    assert results[0].success is False
    mock_killpg.assert_not_called()  # kill_session never reached


# ---------------------------------------------------------------------------
# SELinux not available → graceful degradation, no backend
# ---------------------------------------------------------------------------


@patch("retrace.preventive.shutil.which", return_value=None)
def test_selinux_not_available_returns_no_backend(mock_which):
    backend = SELinuxBackend()
    assert backend.is_available() is False

    manager = PreventiveManager(
        backends={"selinux": backend},
        severity_map={"critical": ["deny"]},
    )
    results = manager.enforce(_event(severity=Severity.CRITICAL))

    assert len(results) == 1
    assert results[0].action == "deny"
    assert results[0].success is False
    assert results[0].detail == "no available backend"
    assert results[0].backend == "none"


# ---------------------------------------------------------------------------
# Deny resolves the binary from the command and relabels it
# ---------------------------------------------------------------------------


@patch("retrace.preventive.shutil.which", return_value="/usr/bin/chcon")
@patch("retrace.preventive.subprocess.run")
@patch("retrace.preventive.os.path.exists", return_value=True)
def test_deny_relabels_binary_with_etc_t(mock_exists, mock_run, mock_which):
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    backend = SELinuxBackend()
    result = backend.deny(_event(command="/usr/bin/curl http://evil.example.com"))

    assert result.success is True
    call_args = str(mock_run.call_args)
    assert "chcon" in call_args
    assert "-t" in call_args
    assert "etc_t" in call_args
    assert "/usr/bin/curl" in call_args


# ---------------------------------------------------------------------------
# Deny fails gracefully when no resolvable binary
# ---------------------------------------------------------------------------


@patch("retrace.preventive.shutil.which", return_value="/usr/bin/chcon")
@patch("retrace.preventive.subprocess.run")
@patch("retrace.preventive.os.path.exists", return_value=True)
def test_deny_fails_when_no_binary(mock_exists, mock_run, mock_which):
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    backend = SELinuxBackend()
    result = backend.deny(_event(command=""))  # empty command → no binary

    assert result.success is False
    assert result.action == "deny"
    assert "no resolvable binary" in result.detail


# ---------------------------------------------------------------------------
# Kill session fails gracefully when no pid
# ---------------------------------------------------------------------------


@patch("retrace.preventive.shutil.which", return_value="/usr/bin/chcon")
@patch("retrace.preventive.subprocess.run")
@patch("retrace.preventive.os.path.exists", return_value=True)
def test_kill_session_fails_when_no_pid(mock_exists, mock_run, mock_which):
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

    backend = SELinuxBackend()
    result = backend.kill_session(_event(pid=None))

    assert result.success is False
    assert result.action == "kill_session"
    assert "no pid in event" in result.detail
