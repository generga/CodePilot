"""State contracts for the CodePilot workflow."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class CodePilotPhase(StrEnum):
    PLANNING = "planning"
    SEARCHING = "searching"
    PATCH_READY = "patch_ready"
    WAITING_APPROVAL = "waiting_approval"
    TESTING = "testing"
    FIXING = "fixing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class CodePilotState:
    issue: str
    repo_path: Path
    phase: CodePilotPhase = CodePilotPhase.PLANNING
    plan: list[str] = field(default_factory=list)
    relevant_files: list[str] = field(default_factory=list)
    patch: str | None = None
    patch_paths: list[str] = field(default_factory=list)
    patch_applied: bool = False
    # True between applying a patch and running tests on it; blocks a new proposal.
    awaiting_tests: bool = False
    test_output: str | None = None
    tests_passed: bool | None = None
    errors: list[str] = field(default_factory=list)
    attempts: int = 0
    max_attempts: int = 3
    cancel_requested: bool = False
    # One entry per proposed patch: diff, review decision, apply and test outcome.
    patch_history: list[dict[str, Any]] = field(default_factory=list)
    # Isolated copy of the repository where patches and tests run; None means the
    # original repository is modified directly.
    workspace_path: Path | None = None
    # Unified diff of everything the run changed, computed against the original.
    final_diff: str | None = None
    # True once the final diff has been applied to the original repository.
    merged: bool = False

    @property
    def work_path(self) -> Path:
        """Where tools operate: the isolated workspace when there is one."""

        return self.workspace_path or self.repo_path

    def can_retry(self) -> bool:
        return self.attempts < self.max_attempts

    def current_patch_entry(self) -> dict[str, Any] | None:
        return self.patch_history[-1] if self.patch_history else None

    def fail(self, message: str) -> None:
        self.errors.append(message)
        self.phase = CodePilotPhase.FAILED

    def request_cancel(self) -> None:
        self.cancel_requested = True

    def cancel(self, message: str = "run cancelled") -> None:
        self.cancel_requested = True
        if message not in self.errors:
            self.errors.append(message)
        self.phase = CodePilotPhase.CANCELLED
