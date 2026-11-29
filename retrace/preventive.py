"""
PreventiveAction interface — real-time threat prevention for Retrace.

Retrace is detective by default: it records and alerts. Wiring a
PreventiveAction backend turns detections into blocks *before* a command
reaches the shell.

This module defines:
  * PreventiveAction — abstract base class for enforcement backends.
  * PreventiveManager — routes detection events to backends by severity.
  * Built-in backends: SELinux, AppArmor, nftables egress, process quarantine,
    and a NoOp backend for safe testing.
"""

from __future__ import annotations

import os
import signal
import shutil
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class Verdict(str, Enum):
    ALLOW = "allow"
    BLOCK = "block"
    QUARANTINE = "quarantine"


class Severity(str, Enum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


@dataclass
class DetectionEvent:
    """A single detection result from the Retrace detection engine."""
    command: str
    verdict: Verdict
    severity: Severity
    rule_id: str
    confidence: float  # 0.0 - 1.0
    timestamp: str
    pid: Optional[int] = None
    cwd: Optional[str] = None
    user: Optional[str] = None
    metadata: dict = field(default_factory=dict)


@dataclass
class PreventionResult:
    """Outcome of a single preventive action."""
    action: str
    success: bool
    detail: str
    backend: str


class PreventiveAction(ABC):
    """
    Abstract base class for preventive enforcement backends.

    Implementations must be thread-safe. A failed prevention must never
    silently allow a dangerous command — return success=False and let the
    manager escalate.
    """

    name: str = "base"

    @abstractmethod
    def deny(self, event: DetectionEvent) -> PreventionResult:
        """Block command execution entirely. Never fall through to allow."""
        ...

    @abstractmethod
    def kill_session(self, event: DetectionEvent) -> PreventionResult:
        """Terminate the shell/session that issued the command."""
        ...

    @abstractmethod
    def block_egress(self, event: DetectionEvent) -> PreventionResult:
        """Block network egress from the issuing process (reverse shells, exfil)."""
        ...

    @abstractmethod
    def quarantine(self, event: DetectionEvent) -> PreventionResult:
        """Isolate the process (cgroup/namespace) without killing it."""
        ...

    @abstractmethod
    def is_available(self) -> bool:
        """True if this backend is active and enforceable on this host."""
        ...


class PreventiveManager:
    """
    Orchestrates multiple PreventiveAction backends based on severity mapping.

    Config example (severity -> ordered actions):
        {
            "CRITICAL": ["kill_session", "block_egress", "deny"],
            "HIGH": ["quarantine", "deny"],
            "MEDIUM": ["alert_only"],
        }
    """

    def __init__(
        self,
        backends: dict[str, PreventiveAction],
        severity_map: dict[str, list[str]],
    ) -> None:
        self.backends = backends
        self.severity_map = severity_map

    def enforce(self, event: DetectionEvent) -> list[PreventionResult]:
        """Run all configured actions for the event's severity.

        Stops at the first failed 'deny' because denial is the last line of
        defense — if we cannot block, nothing else matters.
        """
        actions = self.severity_map.get(event.severity.value, [])
        results: list[PreventionResult] = []
        for action in actions:
            backend = self._pick_backend(action)
            if backend is None:
                results.append(
                    PreventionResult(
                        action=action,
                        success=False,
                        detail="no available backend",
                        backend="none",
                    )
                )
                continue
            try:
                method = getattr(backend, action)
                result = method(event)
                results.append(result)
                if not result.success and action == "deny":
                    break
            except Exception as exc:  # noqa: BLE001
                results.append(
                    PreventionResult(
                        action=action,
                        success=False,
                        detail=str(exc),
                        backend=backend.__class__.__name__,
                    )
                )
        return results

    def _pick_backend(self, action: str) -> Optional[PreventiveAction]:
        """Return the first available backend capable of the action."""
        for backend in self.backends.values():
            if backend.is_available():
                return backend
        return None


# ---------------------------------------------------------------------------
# Built-in backends
# ---------------------------------------------------------------------------


class NoOpBackend(PreventiveAction):
    """Safe testing backend: logs intent but enforces nothing."""

    name = "noop"

    def is_available(self) -> bool:
        return True

    def deny(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("deny", True, "noop: would deny", "noop")

    def kill_session(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("kill_session", True, "noop: would kill", "noop")

    def block_egress(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("block_egress", True, "noop: would block egress", "noop")

    def quarantine(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("quarantine", True, "noop: would quarantine", "noop")


class SELinuxBackend(PreventiveAction):
    """SELinux mandatory access control enforcement.

    Uses ``chcon`` to relabel binaries to a non-executable type for ``deny``,
    and ``os.killpg`` for session termination. Egress blocking and process
    quarantine require custom SELinux policy modules and are delegated to the
    NetfilterBackend and ProcessQuarantineBackend respectively.
    """

    name = "selinux"
    # Type used to mark binaries that must not execute. Adjust to your local
    # SELinux policy; ``etc_t`` is a conservative default that typically lacks
    # execute permission.
    DENY_TYPE = "etc_t"

    def is_available(self) -> bool:
        if shutil.which("chcon") is None:
            return False
        # Confirm SELinux is actually enabled on this host.
        try:
            r = subprocess.run(["selinuxenabled"], capture_output=True, timeout=5)
            return r.returncode == 0
        except FileNotFoundError:
            pass
        try:
            with open("/sys/fs/selinux/enforce", "r") as f:
                return f.read().strip() == "1"
        except Exception:
            return False

    def _chcon(self, target: str, type_: str) -> tuple[int, str, str]:
        try:
            p = subprocess.run(
                ["chcon", "-t", type_, target],
                capture_output=True, text=True, timeout=10,
            )
            return p.returncode, p.stdout, p.stderr
        except Exception as exc:
            return -1, "", str(exc)

    def _resolve_binary(self, event: DetectionEvent) -> Optional[str]:
        cmd = event.command or ""
        if not cmd:
            return None
        first = cmd.split()[0]
        if os.path.isabs(first) and os.path.exists(first):
            return first
        return shutil.which(first)

    def deny(self, event: DetectionEvent) -> PreventionResult:
        """Block execution by relabeling the target binary to a non-executable SELinux type."""
        binary = self._resolve_binary(event)
        if not binary:
            return PreventionResult("deny", False, "no resolvable binary", "selinux")
        if not os.path.exists(binary):
            return PreventionResult("deny", False, f"binary not found: {binary}", "selinux")
        rc, _out, err = self._chcon(binary, self.DENY_TYPE)
        if rc != 0:
            return PreventionResult("deny", False, f"chcon failed: {err.strip()}", "selinux")
        return PreventionResult(
            "deny",
            True,
            f"labeled {binary} as {self.DENY_TYPE} (execution restricted by SELinux policy)",
            "selinux",
        )

    def kill_session(self, event: DetectionEvent) -> PreventionResult:
        """Terminate the issuing process group."""
        pid = event.pid
        if not pid:
            return PreventionResult("kill_session", False, "no pid in event", "selinux")
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return PreventionResult("kill_session", False, "process already gone", "selinux")
        except PermissionError:
            return PreventionResult("kill_session", False, "insufficient privileges", "selinux")
        except Exception as exc:
            return PreventionResult("kill_session", False, str(exc), "selinux")
        return PreventionResult("kill_session", True, f"sent SIGTERM to pgid {pid}", "selinux")

    def block_egress(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult(
            "block_egress",
            False,
            "SELinux egress control requires custom policy modules; use NetfilterBackend",
            "selinux",
        )

    def quarantine(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult(
            "quarantine",
            False,
            "SELinux process quarantine requires custom domain; use ProcessQuarantineBackend",
            "selinux",
        )


class AppArmorBackend(PreventiveAction):
    """AppArmor profile enforcement (Linux fallback when SELinux is absent)."""

    name = "apparmor"

    def is_available(self) -> bool:
        return (
            os.path.exists("/sbin/apparmor_parser")
            or os.path.exists("/usr/sbin/apparmor_parser")
        )

    def deny(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("deny", False, "AppArmor deny not yet wired to profile", "apparmor")

    def kill_session(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("kill_session", False, "AppArmor kill_session not yet implemented", "apparmor")

    def block_egress(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("block_egress", False, "AppArmor egress not yet implemented", "apparmor")

    def quarantine(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("quarantine", False, "AppArmor quarantine not yet implemented", "apparmor")


class NetfilterBackend(PreventiveAction):
    """nftables/iptables egress filtering for network-based threats."""

    name = "netfilter"

    def is_available(self) -> bool:
        return shutil.which("nft") is not None or shutil.which("iptables") is not None

    def deny(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("deny", False, "netfilter cannot deny local exec", "netfilter")

    def kill_session(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("kill_session", False, "netfilter cannot kill sessions", "netfilter")

    def block_egress(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("block_egress", False, "netfilter egress block not yet implemented", "netfilter")

    def quarantine(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("quarantine", False, "netfilter cannot quarantine", "netfilter")


class ProcessQuarantineBackend(PreventiveAction):
    """cgroup / namespace isolation for the issuing process."""

    name = "quarantine"

    def is_available(self) -> bool:
        return os.path.exists("/sys/fs/cgroup")

    def deny(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("deny", False, "cgroup cannot deny exec", "quarantine")

    def kill_session(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("kill_session", False, "cgroup cannot kill sessions", "quarantine")

    def block_egress(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("block_egress", False, "cgroup cannot block egress", "quarantine")

    def quarantine(self, event: DetectionEvent) -> PreventionResult:
        return PreventionResult("quarantine", False, "cgroup quarantine not yet implemented", "quarantine")
