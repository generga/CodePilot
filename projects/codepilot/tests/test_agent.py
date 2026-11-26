import difflib
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest
from agent_shared import (
    ModelResponse,
    ScriptedModel,
    Settings,
    ToolCall,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    TraceRecorder,
)
from codepilot import SqliteApprovalSessionStore
from codepilot.agent import CodePilotAgent
from codepilot.cli import build_model, main
from codepilot.state import CodePilotPhase


def make_patch(path: str, before: str, after: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def test_agent_runs_search_patch_approval_and_tests(tmp_path: Path):
    fixture = Path(__file__).parents[1] / "fixtures" / "user-service"
    repo = tmp_path / "user-service"
    shutil.copytree(fixture, repo)
    source = repo / "user" / "service.py"
    before = source.read_text(encoding="utf-8")
    after = before.replace(
        "    return email.strip().lower()\n",
        '    if email is None:\n        raise ValueError("email is required")\n    return email.strip().lower()\n',
    )
    patch = make_patch("user/service.py", before, after)
    model = ScriptedModel(
        [
            ModelResponse(tool_calls=(ToolCall("1", "search_code", {"query": "normalize_email"}),)),
            ModelResponse(tool_calls=(ToolCall("2", "read_file", {"path": "user/service.py"}),)),
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "3",
                        "propose_patch",
                        {"patch": patch, "paths": ["user/service.py"]},
                    ),
                )
            ),
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "4",
                        "run_tests",
                        {"command": [sys.executable, "-m", "pytest", "tests/test_user.py", "-q"]},
                    ),
                )
            ),
            ModelResponse(content="修复完成，测试已通过。"),
        ]
    )

    trace = TraceRecorder()
    result = CodePilotAgent(model, approval_callback=lambda state: True, trace=trace).run(
        "修复邮箱为空时的异常", repo
    )

    assert result.state.phase == CodePilotPhase.COMPLETED
    assert result.state.patch_applied is True
    assert result.state.tests_passed is True
    assert result.final_message == "修复完成，测试已通过。"
    assert "approval.requested" in [event["name"] for event in trace.events()]
    assert "email is required" in source.read_text(encoding="utf-8")
    assert len(model.requests) == 5


def test_agent_pauses_without_approval_callback(tmp_path: Path):
    source = tmp_path / "service.py"
    source.write_text("def run():\n    return 1\n", encoding="utf-8")
    patch = make_patch("service.py", source.read_text(encoding="utf-8"), "def run():\n    return 2\n")
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall("1", "propose_patch", {"patch": patch, "paths": ["service.py"]}),
                )
            )
        ]
    )

    result = CodePilotAgent(model).run("change return value", tmp_path)

    assert result.state.phase == CodePilotPhase.WAITING_APPROVAL
    assert source.read_text(encoding="utf-8") == "def run():\n    return 1\n"


def test_agent_session_approval_resumes_with_original_model_context(tmp_path: Path):
    source = tmp_path / "service.py"
    source.write_text("def run():\n    return 1\n", encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_service.py").write_text(
        "from service import run\n\n\ndef test_run():\n    assert run() == 2\n",
        encoding="utf-8",
    )
    patch = make_patch("service.py", source.read_text(encoding="utf-8"), "def run():\n    return 2\n")
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall("patch-1", "propose_patch", {"patch": patch, "paths": ["service.py"]}),
                )
            ),
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "tests-1",
                        "run_tests",
                        {"command": [sys.executable, "-m", "pytest", "tests", "-q"]},
                    ),
                )
            ),
            ModelResponse(content="修复完成，测试已通过。"),
        ]
    )

    paused = CodePilotAgent(model).run("change return value", tmp_path)

    assert paused.approval_required is True
    assert paused.session is not None
    resumed = paused.session.approve(True)

    assert resumed.state.phase == CodePilotPhase.COMPLETED
    assert resumed.final_message == "修复完成，测试已通过。"
    assert source.read_text(encoding="utf-8") == "def run():\n    return 2\n"
    resumed_request = model.requests[1]
    assert [message["role"] for message in resumed_request.messages] == [
        "system",
        "user",
        "assistant",
        "tool",
    ]
    tool_message = resumed_request.messages[-1]
    assert tool_message["tool_call_id"] == "patch-1"
    assert json.loads(tool_message["content"])["status"] == "applied"


def test_agent_session_rejection_is_idempotently_closed(tmp_path: Path):
    source = tmp_path / "service.py"
    original = "def run():\n    return 1\n"
    source.write_text(original, encoding="utf-8")
    patch = make_patch("service.py", original, "def run():\n    return 2\n")
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall("patch-1", "propose_patch", {"patch": patch, "paths": ["service.py"]}),
                )
            )
        ]
    )

    paused = CodePilotAgent(model).run("change return value", tmp_path)
    assert paused.session is not None

    rejected = paused.session.approve(False)

    assert rejected.state.phase == CodePilotPhase.FAILED
    assert rejected.state.patch_applied is False
    assert source.read_text(encoding="utf-8") == original
    with pytest.raises(RuntimeError, match="already been resolved"):
        paused.session.approve(True)


def test_agent_cannot_apply_a_file_outside_declared_patch_paths(tmp_path: Path):
    source = tmp_path / "service.py"
    original = "def run():\n    return 1\n"
    source.write_text(original, encoding="utf-8")
    patch = make_patch("service.py", original, "def run():\n    return 2\n")
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "1",
                        "propose_patch",
                        {"patch": patch, "paths": ["other.py"]},
                    ),
                )
            ),
        ]
    )

    paused = CodePilotAgent(model).run("change return value", tmp_path)
    assert paused.session is not None
    result = paused.session.approve(True)

    assert result.state.phase == CodePilotPhase.FAILED
    assert result.state.patch_applied is False
    assert source.read_text(encoding="utf-8") == original


def test_agent_stops_at_tool_boundary_when_cancelled(tmp_path: Path):
    model = ScriptedModel(
        [ModelResponse(tool_calls=(ToolCall("1", "cancel", {}),))]
    )

    def build_registry(state):
        def cancel(_arguments):
            state.request_cancel()
            return ToolResult.success({"cancel_requested": True})

        return ToolRegistry(
            [
                ToolSpec(
                    "cancel",
                    "Request cancellation for the current run.",
                    {"type": "object", "properties": {}, "additionalProperties": False},
                    cancel,
                )
            ]
        )

    result = CodePilotAgent(model, tool_registry_factory=build_registry).run(
        "cancel this run", tmp_path
    )

    assert result.state.phase == CodePilotPhase.CANCELLED
    assert result.state.errors == ["run cancelled"]


def test_sqlite_session_can_resume_after_agent_restart(tmp_path: Path):
    source = tmp_path / "service.py"
    source.write_text("def run():\n    return 1\n", encoding="utf-8")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_service.py").write_text(
        "from service import run\n\n\ndef test_run():\n    assert run() == 2\n",
        encoding="utf-8",
    )
    patch = make_patch("service.py", source.read_text(encoding="utf-8"), "def run():\n    return 2\n")
    store_path = tmp_path / "state" / "approvals.sqlite3"
    first_model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall("patch-1", "propose_patch", {"patch": patch, "paths": ["service.py"]}),
                )
            )
        ]
    )
    first_agent = CodePilotAgent(
        first_model,
        session_store=SqliteApprovalSessionStore(store_path),
    )

    paused = first_agent.run("change return value", tmp_path)

    assert paused.session_id is not None
    persisted = SqliteApprovalSessionStore(store_path).get(paused.session_id)
    assert persisted is not None
    assert persisted.status == "pending"
    assert persisted.state["issue"] == "change return value"

    second_model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "tests-1",
                        "run_tests",
                        {"command": [sys.executable, "-m", "pytest", "tests", "-q"]},
                    ),
                )
            ),
            ModelResponse(content="恢复后修复完成。"),
        ]
    )
    restarted_agent = CodePilotAgent(
        second_model,
        session_store=SqliteApprovalSessionStore(store_path),
    )
    restored = restarted_agent.resume(paused.session_id)
    assert restored.session is not None
    completed = restored.session.approve(True)

    assert completed.state.phase == CodePilotPhase.COMPLETED
    assert completed.final_message == "恢复后修复完成。"
    assert source.read_text(encoding="utf-8") == "def run():\n    return 2\n"
    assert SqliteApprovalSessionStore(store_path).get(paused.session_id).status == "approved"


def test_sqlite_session_allows_only_one_approval_decision(tmp_path: Path):
    source = tmp_path / "service.py"
    original = "def run():\n    return 1\n"
    source.write_text(original, encoding="utf-8")
    patch = make_patch("service.py", original, "def run():\n    return 2\n")
    store_path = tmp_path / "approvals.sqlite3"
    store = SqliteApprovalSessionStore(store_path)
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall("patch-1", "propose_patch", {"patch": patch, "paths": ["service.py"]}),
                )
            )
        ]
    )
    paused = CodePilotAgent(model, session_store=store).run("change return value", tmp_path)
    assert paused.session_id is not None

    first = CodePilotAgent(
        ScriptedModel([]),
        session_store=SqliteApprovalSessionStore(store_path),
    ).resume(paused.session_id)
    second = CodePilotAgent(
        ScriptedModel([]),
        session_store=SqliteApprovalSessionStore(store_path),
    ).resume(paused.session_id)

    assert first.session is not None
    first.session.approve(False)
    assert second.session is not None
    with pytest.raises(RuntimeError, match="already been resolved"):
        second.session.approve(False)
    assert source.read_text(encoding="utf-8") == original


def test_agent_accepts_custom_prompt_and_tool_registry_factory(tmp_path: Path):
    model = ScriptedModel([ModelResponse(content="no-op")])
    seen_states = []

    def build_registry(state):
        seen_states.append(state)
        return ToolRegistry()

    result = CodePilotAgent(
        model,
        system_prompt="You are an AIOps change assistant.",
        tool_registry_factory=build_registry,
    ).run("inspect a service incident", tmp_path)

    assert result.state.phase == CodePilotPhase.FAILED
    assert seen_states[0].issue == "inspect a service incident"
    assert model.requests[0].messages[0]["content"] == "You are an AIOps change assistant."


def test_offline_cli_completes_demo(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    trace_file = tmp_path / "traces" / "offline.jsonl"

    assert main(["--offline-demo", "--approve", "--trace-file", str(trace_file)]) == 0

    output = capsys.readouterr().out
    assert "状态: completed" in output
    assert "测试通过: True" in output
    trace_lines = trace_file.read_text(encoding="utf-8").splitlines()
    assert '"name": "run.started"' in trace_lines[0]
    assert '"name": "run.completed"' in trace_lines[-1]


def test_offline_cli_prints_patch_when_approval_is_missing(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    assert main(["--offline-demo"]) == 1

    output = capsys.readouterr().out
    assert "状态: waiting_approval" in output
    assert "待审批补丁:" in output
    assert "email is required" in output


def test_deepseek_model_requires_api_key(tmp_path: Path):
    settings = Settings(
        model_provider="deepseek",
        model_base_url="https://api.deepseek.com",
        model_name="deepseek-chat",
    )

    import pytest

    with pytest.raises(ValueError, match="MODEL_API_KEY"):
        build_model(settings, tmp_path, offline=False)


def test_sqlite_store_migrates_legacy_approval_status_constraint(tmp_path: Path):
    store_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(store_path) as connection:
        connection.execute(
            """
            CREATE TABLE approval_sessions (
                session_id TEXT PRIMARY KEY,
                repo_path TEXT NOT NULL,
                state_json TEXT NOT NULL,
                messages_json TEXT NOT NULL,
                next_step INTEGER NOT NULL CHECK (next_step > 0),
                tool_message_index INTEGER NOT NULL CHECK (tool_message_index >= 0),
                status TEXT NOT NULL CHECK (
                    status IN ('pending', 'approved', 'rejected', 'failed')
                ),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO approval_sessions (
                session_id, repo_path, state_json, messages_json,
                next_step, tool_message_index, status, created_at, updated_at
            ) VALUES ('legacy-1', ?, '{}', '[]', 1, 0, 'pending', 'now', 'now')
            """,
            (str(tmp_path),),
        )

    store = SqliteApprovalSessionStore(store_path)
    store.cancel("legacy-1", resolved_by="bob")

    record = store.get("legacy-1")
    assert record is not None
    assert record.status == "cancelled"
    assert record.resolved_by == "bob"


def _failing_add_repo(tmp_path: Path) -> Path:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8"
    )
    return tmp_path


_TEST_COMMAND = {"command": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]}


def test_agent_can_propose_a_follow_up_patch_after_tests_fail(tmp_path: Path):
    repo = _failing_add_repo(tmp_path)
    source = (repo / "calc.py").read_text(encoding="utf-8")
    wrong = make_patch("calc.py", source, source.replace("a - b", "a * b"))
    right = make_patch(
        "calc.py", source.replace("a - b", "a * b"), source.replace("a - b", "a + b")
    )
    model = ScriptedModel(
        [
            ModelResponse(tool_calls=(ToolCall("1", "propose_patch", {"patch": wrong, "paths": ["calc.py"]}),)),
            ModelResponse(tool_calls=(ToolCall("2", "run_tests", _TEST_COMMAND),)),
            ModelResponse(tool_calls=(ToolCall("3", "propose_patch", {"patch": right, "paths": ["calc.py"]}),)),
            ModelResponse(tool_calls=(ToolCall("4", "run_tests", _TEST_COMMAND),)),
            ModelResponse(content="fixed"),
        ]
    )

    result = CodePilotAgent(model, approval_callback=lambda state: True).run("fix add", repo)

    assert result.state.phase == CodePilotPhase.COMPLETED, result.state.errors
    assert result.state.attempts == 1
    assert "a + b" in (repo / "calc.py").read_text(encoding="utf-8")


def test_agent_fails_with_reason_when_fix_attempts_are_exhausted(tmp_path: Path):
    repo = _failing_add_repo(tmp_path)
    source = (repo / "calc.py").read_text(encoding="utf-8")
    wrong = make_patch("calc.py", source, source.replace("a - b", "a * b"))
    model = ScriptedModel(
        [
            ModelResponse(tool_calls=(ToolCall("1", "propose_patch", {"patch": wrong, "paths": ["calc.py"]}),)),
            ModelResponse(tool_calls=(ToolCall("2", "run_tests", _TEST_COMMAND),)),
        ]
    )

    agent = CodePilotAgent(model, approval_callback=lambda state: True)
    original_run = agent.run

    def run_with_one_attempt(issue, repo_path, **kwargs):
        def limit(state):
            state.max_attempts = 1
        return original_run(issue, repo_path, state_callback=limit, **kwargs)

    result = run_with_one_attempt("fix add", repo)

    assert result.state.phase == CodePilotPhase.FAILED
    assert "tests still failing after 1 patch attempts" in result.state.errors


def test_approved_continuation_settles_when_the_model_fails(tmp_path: Path):
    repo = _failing_add_repo(tmp_path)
    source = (repo / "calc.py").read_text(encoding="utf-8")
    right = make_patch("calc.py", source, source.replace("a - b", "a + b"))
    model = ScriptedModel(
        [ModelResponse(tool_calls=(ToolCall("1", "propose_patch", {"patch": right, "paths": ["calc.py"]}),))]
    )
    paused = CodePilotAgent(model).run("fix add", repo)
    assert paused.session is not None

    # The scripted model has no responses left, so the continuation raises.
    result = paused.session.approve(True)

    assert result.state.phase == CodePilotPhase.FAILED
    assert any("continuation failed" in error for error in result.state.errors)


def test_pause_answers_every_tool_call_in_the_same_model_turn(tmp_path: Path):
    repo = _failing_add_repo(tmp_path)
    source = (repo / "calc.py").read_text(encoding="utf-8")
    right = make_patch("calc.py", source, source.replace("a - b", "a + b"))
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall("1", "propose_patch", {"patch": right, "paths": ["calc.py"]}),
                    ToolCall("2", "read_file", {"path": "calc.py"}),
                )
            ),
            ModelResponse(tool_calls=(ToolCall("3", "run_tests", _TEST_COMMAND),)),
            ModelResponse(content="fixed"),
        ]
    )
    paused = CodePilotAgent(model).run("fix add", repo)
    assert paused.session is not None

    result = paused.session.approve(True)

    assert result.state.phase == CodePilotPhase.COMPLETED, result.state.errors
    continuation_request = model.requests[1]
    answered = [m["tool_call_id"] for m in continuation_request.messages if m["role"] == "tool"]
    assert answered == ["1", "2"]
    assert '"status": "applied"' in continuation_request.messages[3]["content"]


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    return _failing_add_repo(repo)


def _store_and_agent(tmp_path: Path, responses: list[ModelResponse]):
    store = SqliteApprovalSessionStore(tmp_path / "review.sqlite3")
    model = ScriptedModel(responses)
    return store, model, CodePilotAgent(model, session_store=store)


def _propose(call_id: str, patch: str) -> ModelResponse:
    return ModelResponse(
        tool_calls=(ToolCall(call_id, "propose_patch", {"patch": patch, "paths": ["calc.py"]}),)
    )


def test_request_changes_returns_the_comment_and_allows_a_revised_patch(tmp_path: Path):
    repo = _repo(tmp_path)
    source = (repo / "calc.py").read_text(encoding="utf-8")
    first = make_patch("calc.py", source, source.replace("a - b", "a * b"))
    second = make_patch("calc.py", source, source.replace("a - b", "a + b"))
    store, model, agent = _store_and_agent(
        tmp_path,
        [
            _propose("1", first),
            _propose("2", second),
            ModelResponse(tool_calls=(ToolCall("3", "run_tests", _TEST_COMMAND),)),
            ModelResponse(content="fixed"),
        ],
    )

    paused = agent.run("fix add", repo, created_by="alice")
    assert paused.session is not None
    second_round = paused.session.decide(
        "request_changes", resolved_by="bob", comment="multiplication is wrong"
    )

    assert (repo / "calc.py").read_text(encoding="utf-8") == source  # nothing applied
    assert second_round.approval_required
    assert second_round.state.attempts == 1
    tool_message = json.loads(model.requests[1].messages[-1]["content"])
    assert tool_message["status"] == "changes_requested"
    assert tool_message["reviewer_comment"] == "multiplication is wrong"
    record = store.get(paused.session_id)
    assert record is not None and record.status == "changes_requested"
    assert record.comment == "multiplication is wrong"

    done = second_round.session.decide("approve", resolved_by="bob")

    assert done.state.phase == CodePilotPhase.COMPLETED, done.state.errors
    history = done.state.patch_history
    assert [entry["decision"] for entry in history] == ["request_changes", "approve"]
    assert history[0]["applied"] is False and history[1]["applied"] is True
    assert history[1]["tests_passed"] is True


def test_request_changes_shares_the_attempt_limit(tmp_path: Path):
    repo = _repo(tmp_path)
    source = (repo / "calc.py").read_text(encoding="utf-8")
    patch = make_patch("calc.py", source, source.replace("a - b", "a * b"))
    _, _, agent = _store_and_agent(tmp_path, [_propose(str(i), patch) for i in range(3)])

    run = agent.run("fix add", repo, created_by="alice")
    for _ in range(2):
        assert run.session is not None
        run = run.session.decide("request_changes", resolved_by="bob", comment="try again")
        assert run.approval_required
    assert run.session is not None
    run = run.session.decide("request_changes", resolved_by="bob", comment="still wrong")

    assert run.state.phase == CodePilotPhase.FAILED
    assert "attempts exhausted" in run.state.errors[-1]
    assert (repo / "calc.py").read_text(encoding="utf-8") == source


def test_request_changes_requires_a_comment_and_known_decision(tmp_path: Path):
    repo = _repo(tmp_path)
    source = (repo / "calc.py").read_text(encoding="utf-8")
    patch = make_patch("calc.py", source, source.replace("a - b", "a + b"))
    store, _, agent = _store_and_agent(tmp_path, [_propose("1", patch)])
    paused = agent.run("fix add", repo)
    assert paused.session is not None

    with pytest.raises(ValueError):
        paused.session.decide("request_changes", resolved_by="bob", comment="  ")
    with pytest.raises(ValueError):
        paused.session.decide("maybe", resolved_by="bob")
    with pytest.raises(ValueError):
        paused.session.decide("request_changes", resolved_by="bob", comment="x" * 4_001)

    record = store.get(paused.session_id)
    assert record is not None and record.status == "pending"


def test_continue_decided_runs_once_and_rejects_a_second_delivery(tmp_path: Path):
    repo = _repo(tmp_path)
    source = (repo / "calc.py").read_text(encoding="utf-8")
    patch = make_patch("calc.py", source, source.replace("a - b", "a + b"))
    store, _, agent = _store_and_agent(
        tmp_path,
        [
            _propose("1", patch),
            ModelResponse(tool_calls=(ToolCall("2", "run_tests", _TEST_COMMAND),)),
            ModelResponse(content="fixed"),
        ],
    )
    paused = agent.run("fix add", repo)
    with pytest.raises(RuntimeError, match="no recorded review decision"):
        agent.continue_decided(paused.session_id)

    store.resolve(paused.session_id, "approve", resolved_by="bob")
    assert agent.continue_decided(paused.session_id).state.phase == CodePilotPhase.COMPLETED
    with pytest.raises(RuntimeError, match="already|not waiting"):
        agent.continue_decided(paused.session_id)


def test_invalid_tool_argument_json_is_reported_to_the_model(tmp_path: Path):
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        "1",
                        "read_file",
                        {},
                        parse_error="tool arguments are not valid JSON: Expecting value at char 0",
                        raw_arguments="{oops",
                    ),
                )
            ),
            ModelResponse(content="giving up"),
        ]
    )

    result = CodePilotAgent(model).run("inspect", tmp_path)

    tool_message = json.loads(model.requests[1].messages[-1]["content"])
    assert "not valid JSON" in tool_message["error"]
    assert result.state.phase == CodePilotPhase.FAILED
    assert "model stopped before a successful test result" in result.state.errors[-1]


def test_legacy_database_gains_review_columns_and_loads_old_state(tmp_path: Path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE approval_sessions (
                session_id TEXT PRIMARY KEY,
                repo_path TEXT NOT NULL,
                state_json TEXT NOT NULL,
                messages_json TEXT NOT NULL,
                next_step INTEGER NOT NULL CHECK (next_step > 0),
                tool_message_index INTEGER NOT NULL CHECK (tool_message_index >= 0),
                status TEXT NOT NULL CHECK (
                    status IN ('pending', 'approved', 'rejected', 'failed', 'cancelled')
                ),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        old_state = {
            "issue": "old",
            "repo_path": str(tmp_path),
            "phase": "waiting_approval",
            "patch": "p",
            "plan": [],
            "relevant_files": [],
            "errors": [],
            "test_output": None,
            "tests_passed": None,
            "patch_paths": ["a.py"],
            "patch_applied": False,
            "attempts": 0,
            "max_attempts": 3,
            "cancel_requested": False,
        }
        connection.execute(
            "INSERT INTO approval_sessions VALUES "
            "('old-1', ?, ?, '[]', 1, 0, 'pending', 'now', 'now')",
            (str(tmp_path), json.dumps(old_state)),
        )

    store = SqliteApprovalSessionStore(path)
    record = store.get("old-1")
    assert record is not None
    state = store.restore_state(record)
    assert state.awaiting_tests is False
    assert state.patch_history == []

    store.resolve("old-1", "request_changes", resolved_by="bob", comment="please revise")
    resolved = store.get("old-1")
    assert resolved is not None
    assert (resolved.status, resolved.decision, resolved.comment) == (
        "changes_requested",
        "request_changes",
        "please revise",
    )
    with sqlite3.connect(path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
    assert "resume_session_id" in columns
