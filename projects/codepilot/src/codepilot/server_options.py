"""Agent options shared by the API process and the worker, read from the environment."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().casefold() in {"1", "true", "yes", "on"}


def agent_isolation_options() -> dict[str, Any]:
    """Isolation is on by default for served runs.

    ``CODEPILOT_ISOLATION=0`` edits the real repository in place (not advised).
    ``CODEPILOT_WORKSPACE_ROOT`` is where per-run copies live.
    ``CODEPILOT_TEST_SANDBOX=docker`` runs tests in a network-less container.
    """

    options: dict[str, Any] = {}
    if _flag("CODEPILOT_ISOLATION", True):
        options["workspace_root"] = Path(
            os.environ.get("CODEPILOT_WORKSPACE_ROOT", ".runtime/codepilot/workspaces")
        )
    sandbox = os.environ.get("CODEPILOT_TEST_SANDBOX", "").strip()
    if sandbox:
        options["test_sandbox"] = sandbox
    return options
