"""Isolated per-run workspaces and the final diff a human can merge."""

from __future__ import annotations

import difflib
import shutil
import uuid
from collections.abc import Iterable
from pathlib import Path

from .tools import SKIP_DIRECTORIES, apply_patch

_IGNORED = SKIP_DIRECTORIES | {".runtime"}


def create_workspace(repo: Path, workspaces_root: Path) -> Path:
    """Copy the repository into a fresh directory; the original is never touched."""

    repo = repo.resolve()
    workspaces_root = workspaces_root.resolve()
    if workspaces_root == repo or repo in workspaces_root.parents:
        raise ValueError("workspace root must not be inside the repository")
    workspaces_root.mkdir(parents=True, exist_ok=True)
    target = workspaces_root / f"{repo.name}-{uuid.uuid4().hex[:12]}"
    shutil.copytree(
        repo,
        target,
        ignore=shutil.ignore_patterns(*_IGNORED, "*.pyc"),
        symlinks=True,
    )
    return target


def remove_workspace(path: Path | None) -> None:
    if path is not None:
        shutil.rmtree(path, ignore_errors=True)


def compute_final_diff(original: Path, workspace: Path, paths: Iterable[str]) -> str:
    """Unified diff of ``paths`` between the original repository and the workspace."""

    chunks: list[str] = []
    for relative in sorted(dict.fromkeys(paths)):
        before_file = original / relative
        after_file = workspace / relative
        before = before_file.read_text(encoding="utf-8").splitlines(True) if before_file.is_file() else []
        after = after_file.read_text(encoding="utf-8").splitlines(True) if after_file.is_file() else []
        if before == after:
            continue
        chunks.append(
            "".join(
                difflib.unified_diff(
                    before,
                    after,
                    fromfile=f"a/{relative}" if before_file.is_file() else "/dev/null",
                    tofile=f"b/{relative}",
                )
            )
        )
    return "".join(chunks)


def merge_final_diff(original: Path, diff: str, paths: Iterable[str]) -> tuple[str, ...]:
    """Apply an approved final diff to the original repository.

    Fails (touching nothing) if the original changed in a way that no longer matches.
    """

    return apply_patch(original, diff, approved=True, allowed_paths=list(paths)).touched_paths
