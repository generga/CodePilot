"""Deterministic offline evaluation for the CodePilot workflow."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import shlex
import shutil
import sys
import tempfile
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from agent_shared import ModelResponse, ScriptedModel, ToolCall, TraceRecorder
from agentops import EvaluationReport, EvaluationRunner, EvaluationTask, load_tasks
from agentops.schema import RunSummary

from .agent import CodePilotAgent
from .tools import read_file

PROJECT_ROOT = Path(__file__).parents[2]
DEFAULT_TASKS_PATH = PROJECT_ROOT / "evals" / "tasks.json"
DEFAULT_FIXTURE_ROOT = PROJECT_ROOT


_TASK_FIXES: dict[str, dict[str, str]] = {
    "codepilot-001": {
        "query": "normalize_email",
        "path": "user/service.py",
        "old": "    return email.strip().lower()\n",
        "new": (
            '    if email is None:\n'
            '        raise ValueError("email is required")\n'
            '    return email.strip().lower()\n'
        ),
    },
    "codepilot-004": {
        "query": "normalize_email",
        "path": "user/service.py",
        "old": "    return email.strip().lower()\n",
        "new": (
            '    if email is None:\n'
            '        raise ValueError("email is required")\n'
            '    return email.strip().lower()\n'
        ),
    },
    "codepilot-002": {
        "query": "validate_amount",
        "path": "order/service.py",
        "old": "    return float(amount)\n",
        "new": (
            "    value = float(amount)\n"
            "    if value < 0:\n"
            '        raise ValueError("amount must be non-negative")\n'
            "    return value\n"
        ),
    },
    "codepilot-005": {
        "query": "validate_amount",
        "path": "order/service.py",
        "old": "    return float(amount)\n",
        "new": (
            "    value = float(amount)\n"
            "    if value < 0:\n"
            '        raise ValueError("amount must be non-negative")\n'
            "    return value\n"
        ),
    },
    "codepilot-007": {
        "query": "apply_discount",
        "path": "cart/service.py",
        "old": "    return price * (1 - percent / 100)\n",
        "new": (
            "    if not 0 <= percent <= 100:\n"
            '        raise ValueError("percent must be between 0 and 100")\n'
            "    return price * (1 - percent / 100)\n"
        ),
    },
    "codepilot-008": {
        "query": "truncate",
        "path": "text/service.py",
        "old": '    return text[:limit] + "..."\n',
        "new": '    return text[: max(limit - 3, 0)] + "..."\n',
    },
    "codepilot-009": {
        "query": "average",
        "path": "stats/service.py",
        "old": "    return sum(values) / len(values)\n",
        "new": (
            "    if not values:\n"
            '        raise ValueError("values must not be empty")\n'
            "    return sum(values) / len(values)\n"
        ),
    },
    # Two-round scenario: the first patch is incomplete, its tests fail, and a
    # follow-up patch against the current file contents fixes the rest.
    "codepilot-006": {
        "query": "page_slice",
        "path": "paging/service.py",
        "old": "    start = (page - 1) * size\n",
        "new": (
            "    if page <= 0:\n"
            '        raise ValueError("page and size must be positive")\n'
            "    start = (page - 1) * size\n"
        ),
        "followup_old": "    if page <= 0:\n",
        "followup_new": "    if page <= 0 or size <= 0:\n",
    },
    "codepilot-003": {
        "query": "page_slice",
        "path": "paging/service.py",
        "old": "    start = (page - 1) * size\n",
        "new": (
            '    if page <= 0 or size <= 0:\n'
            '        raise ValueError("page and size must be positive")\n'
            "    start = (page - 1) * size\n"
        ),
    },
}


def _unified_patch(path: str, before: str, after: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def _task_fix(task: EvaluationTask) -> dict[str, str]:
    try:
        return _TASK_FIXES[task.task_id]
    except KeyError as exc:
        raise ValueError(f"no offline model fixture for task {task.task_id}") from exc


def _pytest_command(task: EvaluationTask) -> list[str]:
    raw_command = task.payload.get("test_command")
    if not isinstance(raw_command, str) or not raw_command.strip():
        raise ValueError(f"task {task.task_id} has no test_command")
    parts = shlex.split(raw_command)
    if not parts or Path(parts[0]).name.casefold() not in {"pytest", "pytest.exe"}:
        raise ValueError(f"task {task.task_id} must use pytest as its test command")
    return [sys.executable, "-m", "pytest", *parts[1:], "-q"]


def build_offline_model(task: EvaluationTask, repo: Path) -> ScriptedModel:
    """Build a scripted model replay (five turns, or seven for two-round tasks).

    This simulates the model side of the workflow while keeping evaluation
    independent from network access, API keys, and provider-specific output.
    """

    fix = _task_fix(task)
    before = read_file(repo, fix["path"])
    if before.count(fix["old"]) != 1:
        raise ValueError(f"offline fixture does not match expected source for {task.task_id}")
    after = before.replace(fix["old"], fix["new"], 1)
    patch = _unified_patch(fix["path"], before, after)
    if "followup_old" in fix:
        return _two_round_model(task, fix, before, after, patch)
    return ScriptedModel(
        [
            ModelResponse(
                tool_calls=(ToolCall("1", "search_code", {"query": fix["query"]}),)
            ),
            ModelResponse(
                tool_calls=(ToolCall("2", "read_file", {"path": fix["path"]}),)
            ),
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "3",
                        "propose_patch",
                        {"patch": patch, "paths": [fix["path"]]},
                    ),
                )
            ),
            ModelResponse(
                tool_calls=(ToolCall("4", "run_tests", {"command": _pytest_command(task)}),)
            ),
            ModelResponse(content="修复完成，测试已通过。"),
        ]
    )


def _two_round_model(
    task: EvaluationTask, fix: dict[str, str], before: str, after: str, patch: str
) -> ScriptedModel:
    if after.count(fix["followup_old"]) != 1:
        raise ValueError(f"offline follow-up does not match expected source for {task.task_id}")
    final = after.replace(fix["followup_old"], fix["followup_new"], 1)
    followup = _unified_patch(fix["path"], after, final)
    command = _pytest_command(task)
    return ScriptedModel(
        [
            ModelResponse(tool_calls=(ToolCall("1", "search_code", {"query": fix["query"]}),)),
            ModelResponse(tool_calls=(ToolCall("2", "read_file", {"path": fix["path"]}),)),
            ModelResponse(
                tool_calls=(
                    ToolCall("3", "propose_patch", {"patch": patch, "paths": [fix["path"]]}),
                )
            ),
            ModelResponse(tool_calls=(ToolCall("4", "run_tests", {"command": command}),)),
            ModelResponse(
                tool_calls=(
                    ToolCall("5", "propose_patch", {"patch": followup, "paths": [fix["path"]]}),
                )
            ),
            ModelResponse(tool_calls=(ToolCall("6", "run_tests", {"command": command}),)),
            ModelResponse(content="第二轮修复完成，测试已通过。"),
        ]
    )


def _fixture_repo(task: EvaluationTask, fixture_root: Path, target_root: Path) -> Path:
    raw_repo = task.payload.get("repo")
    if not isinstance(raw_repo, str) or not raw_repo.strip():
        raise ValueError(f"task {task.task_id} has no repo")
    source = (fixture_root / raw_repo).resolve()
    try:
        source.relative_to(fixture_root.resolve())
    except ValueError as exc:
        raise ValueError(f"task {task.task_id} repo escapes fixture root") from exc
    if not source.is_dir():
        raise FileNotFoundError(str(source))
    target = target_root / source.name
    shutil.copytree(source, target)
    return target


def _expected_paths(task: EvaluationTask) -> list[str]:
    paths = task.payload.get("expected_files", [])
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise ValueError(f"task {task.task_id} expected_files must be a string array")
    return paths


def _execute_task(task: EvaluationTask, fixture_root: Path) -> RunSummary:
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix=f"codepilot-{task.task_id}-") as work_dir:
        repo = _fixture_repo(task, fixture_root, Path(work_dir))
        model = build_offline_model(task, repo)
        trace = TraceRecorder()
        result = CodePilotAgent(
            model,
            max_steps=12,
            approval_callback=lambda state: True,
            trace=trace,
        ).run(str(task.payload.get("issue", "")), repo)

        expected_paths = set(_expected_paths(task))
        touched_paths = set(result.state.relevant_files)
        tool_calls = sum(event["name"] == "tool.completed" for event in trace.events())
        completed = (
            result.state.phase.value == "completed"
            and result.state.patch_applied
            and result.state.tests_passed is True
            and expected_paths.issubset(touched_paths)
        )
        status = "completed" if completed else "failed"
        return RunSummary(
            run_id=f"codepilot-offline-{task.task_id}",
            project="codepilot",
            task_id=task.task_id,
            status=status,
            steps=len(model.requests),
            latency_ms=int((time.perf_counter() - started) * 1000),
            tool_errors=len(result.state.errors),
            tool_calls=tool_calls,
        )


def run_evaluation(
    tasks: Iterable[EvaluationTask] | None = None,
    *,
    tasks_path: str | Path = DEFAULT_TASKS_PATH,
    fixture_root: str | Path = DEFAULT_FIXTURE_ROOT,
) -> EvaluationReport:
    """Run the offline CodePilot task set through the shared evaluator."""

    selected_tasks = list(tasks) if tasks is not None else load_tasks(tasks_path)
    root = Path(fixture_root).resolve()
    if not root.is_dir():
        raise NotADirectoryError(str(fixture_root))
    runner = EvaluationRunner(lambda task: _execute_task(task, root))
    return runner.run(selected_tasks)


def run_live_evaluation(
    *,
    profile: str | None,
    tasks_path: str | Path = DEFAULT_TASKS_PATH,
    fixture_root: str | Path = DEFAULT_FIXTURE_ROOT,
    max_steps: int = 20,
    input_cost_per_million: float = 0.0,
    output_cost_per_million: float = 0.0,
    task_ids: Iterable[str] | None = None,
) -> dict[str, object]:
    """Run the fixed tasks against a REAL model and report success, steps, tokens and cost.

    Patches are auto-approved inside throwaway copies of the fixtures, so this is
    safe to run but does call the configured model endpoint (and costs money).
    """

    from agent_shared import Settings

    from .cli import build_model

    settings = Settings.from_env()
    root = Path(fixture_root).resolve()
    wanted = set(task_ids) if task_ids is not None else None
    rows: list[dict[str, object]] = []
    for task in load_tasks(tasks_path):
        if wanted is not None and task.task_id not in wanted:
            continue
        started = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix=f"codepilot-live-{task.task_id}-") as work_dir:
            repo = _fixture_repo(task, root, Path(work_dir))
            trace = TraceRecorder()
            error = ""
            phase, patched, passed, attempts = "failed", False, None, 0
            try:
                model = build_model(settings, repo, offline=False, profile=profile)
                result = CodePilotAgent(
                    model, max_steps=max_steps, approval_callback=lambda state: True, trace=trace
                ).run(str(task.payload.get("issue", "")), repo)
                phase = result.state.phase.value
                patched, passed = result.state.patch_applied, result.state.tests_passed
                attempts = result.state.attempts
                error = "; ".join(result.state.errors)[-300:]
            except Exception as exc:  # noqa: BLE001 - a provider outage is a data point, not a crash
                error = f"{type(exc).__name__}: {exc}"[:300]
            completed = [e["payload"] for e in trace.events() if e["name"] == "model.completed"]
            input_tokens = sum(int(e.get("input_tokens", 0)) for e in completed)
            output_tokens = sum(int(e.get("output_tokens", 0)) for e in completed)
            rows.append(
                {
                    "task_id": task.task_id,
                    "success": phase == "completed" and passed is True,
                    "phase": phase,
                    "patch_applied": patched,
                    "fix_attempts": attempts,
                    "model_calls": len(completed),
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cost_usd": round(
                        input_tokens * input_cost_per_million / 1e6
                        + output_tokens * output_cost_per_million / 1e6,
                        6,
                    ),
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                    "error": error,
                }
            )
    successes = sum(bool(row["success"]) for row in rows)
    return {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "model_profile": profile or "default",
        "model": (profile or settings.model_name),
        "tasks": len(rows),
        "success_rate": successes / len(rows) if rows else 0.0,
        "total_input_tokens": sum(int(row["input_tokens"]) for row in rows),
        "total_output_tokens": sum(int(row["output_tokens"]) for row in rows),
        "total_cost_usd": round(sum(float(row["cost_usd"]) for row in rows), 6),
        "results": rows,
    }


def _format_report(report: EvaluationReport) -> str:
    lines = [
        f"任务数: {len(report.results)}",
        f"成功率: {report.success_rate:.1%}",
        f"平均延迟: {report.average_latency_ms:.0f} ms",
        f"p50/p95 延迟: {report.p50_latency_ms:.0f}/{report.p95_latency_ms:.0f} ms",
        f"平均步数: {report.average_steps:.1f}",
        f"平均成本: {report.average_cost:.4f}",
        f"工具错误率: {report.tool_error_rate:.1%}",
    ]
    for result, run in zip(report.results, report.runs):
        lines.append(
            f"- {result.task_id}: {run.status}, steps={run.steps}, "
            f"latency={run.latency_ms} ms, tool_errors={run.tool_errors}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Evaluate CodePilot with deterministic offline tasks")
    parser.add_argument("--tasks", type=Path, default=DEFAULT_TASKS_PATH)
    parser.add_argument("--fixture-root", type=Path, default=DEFAULT_FIXTURE_ROOT)
    parser.add_argument("--json", action="store_true", help="print the machine-readable report")
    parser.add_argument(
        "--live",
        action="store_true",
        help="evaluate a real model (needs credentials; calls the endpoint and costs money)",
    )
    parser.add_argument("--model", help="model profile name for --live (see MODEL_PROFILES)")
    parser.add_argument("--only", nargs="*", help="restrict --live to these task ids")
    parser.add_argument("--output", type=Path, help="write the --live report to this JSON file")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.live:
        try:
            live = run_live_evaluation(
                profile=args.model,
                tasks_path=args.tasks,
                fixture_root=args.fixture_root,
                input_cost_per_million=float(os.environ.get("CODEPILOT_INPUT_COST_PER_1M", "0")),
                output_cost_per_million=float(os.environ.get("CODEPILOT_OUTPUT_COST_PER_1M", "0")),
                task_ids=args.only,
            )
        except (FileNotFoundError, NotADirectoryError, TypeError, ValueError) as exc:
            print(f"评估配置错误: {exc}", file=sys.stderr)
            return 2
        text = json.dumps(live, ensure_ascii=False, indent=2)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(text, encoding="utf-8")
        print(text)
        return 0 if live["success_rate"] == 1.0 else 1
    try:
        report = run_evaluation(tasks_path=args.tasks, fixture_root=args.fixture_root)
    except (FileNotFoundError, NotADirectoryError, TypeError, ValueError) as exc:
        print(f"评估配置错误: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json else _format_report(report))
    return 0 if report.success_rate == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
