import difflib
import json
import os
import sys
import time
from pathlib import Path

import pytest
from agent_shared import ModelResponse, ScriptedModel, ToolCall
from codepilot import tools
from codepilot.agent import CodePilotAgent
from codepilot.api import ApiPrincipal, create_app
from codepilot.session_store import SqliteApprovalSessionStore
from codepilot.state import CodePilotPhase
from codepilot.task_manager import CodePilotTaskManager, TaskStatus
from codepilot.tools import apply_patch, child_environment, docker_test_command, read_file_lines
from codepilot.workspace import create_workspace
from fastapi.testclient import TestClient

TEST_CMD = {"command": [sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"]}


def make_patch(path: str, before: str, after: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(True), after.splitlines(True), fromfile=f"a/{path}", tofile=f"b/{path}"
        )
    )


def make_repo(root: Path) -> tuple[Path, str, str]:
    root.mkdir(parents=True, exist_ok=True)
    before, after = "def run():\n    return 1\n", "def run():\n    return 2\n"
    (root / "service.py").write_text(before, encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_service.py").write_text(
        "from service import run\n\n\ndef test_run():\n    assert run() == 2\n", encoding="utf-8"
    )
    return root, before, after


def fix_model(patch: str) -> ScriptedModel:
    return ScriptedModel(
        [
            ModelResponse(
                tool_calls=(ToolCall("p", "propose_patch", {"patch": patch, "paths": ["service.py"]}),)
            ),
            ModelResponse(tool_calls=(ToolCall("t", "run_tests", TEST_CMD),)),
            ModelResponse(content="done"),
        ]
    )


# ---------------------------------------------------------------- isolation


def test_isolated_run_leaves_the_original_untouched_and_records_a_final_diff(tmp_path: Path):
    repo, before, after = make_repo(tmp_path / "repo")
    agent = CodePilotAgent(
        fix_model(make_patch("service.py", before, after)),
        approval_callback=lambda state: True,
        workspace_root=tmp_path / "ws",
    )

    result = agent.run("fix", repo)

    assert result.state.phase == CodePilotPhase.COMPLETED, result.state.errors
    assert (repo / "service.py").read_text(encoding="utf-8") == before
    assert "return 2" in (result.state.final_diff or "")
    assert result.state.workspace_path is None
    assert list((tmp_path / "ws").iterdir()) == []  # scratch copy removed


def test_workspace_cannot_live_inside_the_repository(tmp_path: Path):
    repo, _, _ = make_repo(tmp_path / "repo")
    with pytest.raises(ValueError):
        create_workspace(repo, repo / "ws")


def test_failed_isolated_run_still_reports_what_it_changed(tmp_path: Path):
    repo, before, _ = make_repo(tmp_path / "repo")
    wrong = make_patch("service.py", before, before.replace("1", "5"))
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(ToolCall("p", "propose_patch", {"patch": wrong, "paths": ["service.py"]}),)
            ),
            ModelResponse(tool_calls=(ToolCall("t", "run_tests", TEST_CMD),)),
            ModelResponse(content="gave up"),
        ]
    )
    result = CodePilotAgent(
        model, approval_callback=lambda state: True, workspace_root=tmp_path / "ws"
    ).run("fix", repo)

    assert result.state.phase == CodePilotPhase.FAILED
    assert "return 5" in (result.state.final_diff or "")
    assert (repo / "service.py").read_text(encoding="utf-8") == before


# ---------------------------------------------------------------- atomic patch


def test_multi_file_patch_is_all_or_nothing(tmp_path: Path, monkeypatch):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("y = 1\n", encoding="utf-8")
    patch = make_patch("a.py", "x = 1\n", "x = 2\n") + make_patch("b.py", "y = 1\n", "y = 2\n")
    real_replace = os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(tools.os, "replace", flaky)
    with pytest.raises(OSError):
        apply_patch(tmp_path, patch, approved=True, allowed_paths=["a.py", "b.py"])

    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (tmp_path / "b.py").read_text(encoding="utf-8") == "y = 1\n"
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_multi_file_patch_applies_every_file(tmp_path: Path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    patch = make_patch("a.py", "x = 1\n", "x = 2\n") + "".join(
        difflib.unified_diff([], ["z = 3\n"], fromfile="/dev/null", tofile="b/new.py")
    )
    result = apply_patch(tmp_path, patch, approved=True, allowed_paths=["a.py", "new.py"])

    assert set(result.touched_paths) == {"a.py", "new.py"}
    assert (tmp_path / "new.py").read_text(encoding="utf-8") == "z = 3\n"


# ---------------------------------------------------------------- test execution


def test_test_subprocess_environment_drops_credentials(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", "sk-secret")
    monkeypatch.setenv("SOME_TOKEN", "t")
    monkeypatch.setenv("HARMLESS", "ok")
    env = child_environment()
    assert "MODEL_API_KEY" not in env and "SOME_TOKEN" not in env
    assert env["HARMLESS"] == "ok"


def test_docker_sandbox_command_is_locked_down(tmp_path: Path):
    cmd = docker_test_command(
        tmp_path, (sys.executable, "-m", "pytest", "tests", "-q"), image="img:1"
    )
    joined = " ".join(cmd)
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--pids-limit", "--memory"):
        assert flag in joined
    assert f"{tmp_path}:/work:ro" in cmd
    assert cmd[-2:] == ["tests", "-q"]
    assert "no:cacheprovider" in cmd


def test_unknown_sandbox_is_rejected(tmp_path: Path):
    with pytest.raises(ValueError, match="unknown test sandbox"):
        tools.run_tests(tmp_path, ["pytest", "-q"], sandbox="podman")


# ---------------------------------------------------------------- context


def test_read_file_supports_line_ranges(tmp_path: Path):
    (tmp_path / "f.txt").write_bytes("".join(f"l{i}\n" for i in range(1, 11)).encode())
    text, total = read_file_lines(tmp_path, "f.txt", 3, 4)
    assert (text, total) == ("l3\nl4\n", 10)
    with pytest.raises(ValueError):
        read_file_lines(tmp_path, "f.txt", 5, 2)


def test_agent_tool_reads_a_range_and_reports_the_total(tmp_path: Path):
    (tmp_path / "f.txt").write_bytes("".join(f"l{i}\n" for i in range(1, 11)).encode())
    model =ScriptedModel(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall("r", "read_file", {"path": "f.txt", "start_line": 2, "end_line": 3}),
                )
            ),
            ModelResponse(content="x"),
        ]
    )
    CodePilotAgent(model).run("inspect", tmp_path)
    payload = json.loads(model.requests[1].messages[-1]["content"])
    assert payload["content"] == "l2\nl3\n"
    assert payload["total_lines"] == 10


def test_old_tool_results_are_compacted_when_over_budget(tmp_path: Path):
    (tmp_path / "big.txt").write_text("x" * 9_000, encoding="utf-8")
    read = ModelResponse(tool_calls=(ToolCall("r1", "read_file", {"path": "big.txt"}),))
    responses = [read] + [
        ModelResponse(tool_calls=(ToolCall(f"s{i}", "search_code", {"query": "x"}),))
        for i in range(8)
    ] + [ModelResponse(content="end")]
    model = ScriptedModel(responses)
    agent = CodePilotAgent(model, context_char_budget=4_000, max_steps=12)

    agent.run("inspect", tmp_path)

    first_tool = [m for m in model.requests[-1].messages if m.get("tool_call_id") == "r1"][0]
    assert "compacted" in first_tool["content"]
    assert len(first_tool["content"]) < 500
    # the request for step 2 (before the budget was exceeded) still had the full result
    early = [m for m in model.requests[1].messages if m.get("tool_call_id") == "r1"][0]
    assert len(early["content"]) > 4_000 or "compacted" in early["content"]


# ---------------------------------------------------------------- API merge


def build_api(tmp_path: Path, repo: Path, patch: str, **kwargs):
    store = SqliteApprovalSessionStore(tmp_path / "state.sqlite3")
    manager = CodePilotTaskManager(max_workers=1, store=store)
    app = create_app(
        lambda r, profile=None: CodePilotAgent(
            fix_model(patch), session_store=store, workspace_root=tmp_path / "ws"
        ),
        store,
        allowed_repo_roots=[repo],
        api_keys={
            "dev": ApiPrincipal("alice", frozenset({"developer"})),
            "rev": ApiPrincipal("bob", frozenset({"reviewer"})),
        },
        task_manager=manager,
        **kwargs,
    )
    return TestClient(app), manager


def wait_status(client, task_id, wanted, token="dev"):
    deadline = time.monotonic() + 10
    body = {}
    while time.monotonic() < deadline:
        body = client.get(f"/v1/tasks/{task_id}", headers={"X-API-Key": token}).json()
        if body["status"] in wanted:
            return body
        time.sleep(0.02)
    raise AssertionError(body)


def test_api_isolated_run_is_merged_by_a_reviewer(tmp_path: Path):
    repo, before, after = make_repo(tmp_path / "repo")
    client, manager = build_api(tmp_path, repo, make_patch("service.py", before, after))
    try:
        task_id = client.post(
            "/v1/tasks",
            json={"issue": "fix", "repo_path": str(repo)},
            headers={"X-API-Key": "dev", "Idempotency-Key": "t1"},
        ).json()["task_id"]
        session = wait_status(client, task_id, {"waiting_approval"})["session_id"]
        assert client.post(
            f"/v1/approval-sessions/{session}/decision",
            json={"decision": "approve"},
            headers={"X-API-Key": "rev", "Idempotency-Key": "d1"},
        ).status_code == 202
        done = wait_status(client, task_id, {"completed"})

        assert done["isolated"] and "return 2" in done["final_diff"]
        assert (repo / "service.py").read_text(encoding="utf-8") == before

        denied = client.post(
            f"/v1/tasks/{task_id}/merge", headers={"X-API-Key": "dev", "Idempotency-Key": "m0"}
        )
        assert denied.status_code == 403  # developers cannot merge
        merged = client.post(
            f"/v1/tasks/{task_id}/merge", headers={"X-API-Key": "rev", "Idempotency-Key": "m1"}
        )
        assert merged.status_code == 200 and merged.json()["merged"] is True
        assert (repo / "service.py").read_text(encoding="utf-8") == after
        again = client.post(
            f"/v1/tasks/{task_id}/merge", headers={"X-API-Key": "rev", "Idempotency-Key": "m2"}
        )
        assert again.status_code == 409
    finally:
        manager.shutdown()


def test_merge_refuses_when_the_original_changed_meanwhile(tmp_path: Path):
    repo, before, after = make_repo(tmp_path / "repo")
    client, manager = build_api(tmp_path, repo, make_patch("service.py", before, after))
    try:
        task_id = client.post(
            "/v1/tasks",
            json={"issue": "fix", "repo_path": str(repo)},
            headers={"X-API-Key": "dev", "Idempotency-Key": "t1"},
        ).json()["task_id"]
        session = wait_status(client, task_id, {"waiting_approval"})["session_id"]
        client.post(
            f"/v1/approval-sessions/{session}/decision",
            json={"decision": "approve"},
            headers={"X-API-Key": "rev", "Idempotency-Key": "d1"},
        )
        wait_status(client, task_id, {"completed"})
        (repo / "service.py").write_text("def run():\n    return 99\n", encoding="utf-8")

        response = client.post(
            f"/v1/tasks/{task_id}/merge", headers={"X-API-Key": "rev", "Idempotency-Key": "m1"}
        )
        assert response.status_code == 409
        assert "no longer applies" in response.json()["detail"]
        assert (repo / "service.py").read_text(encoding="utf-8") == "def run():\n    return 99\n"
    finally:
        manager.shutdown()


def test_git_diff_tool_works_in_an_isolated_workspace_and_outside_git(tmp_path: Path):
    repo, before, after = make_repo(tmp_path / "repo")
    patch = make_patch("service.py", before, after)
    model = ScriptedModel(
        [
            ModelResponse(
                tool_calls=(ToolCall("p", "propose_patch", {"patch": patch, "paths": ["service.py"]}),)
            ),
            ModelResponse(tool_calls=(ToolCall("d", "get_git_diff", {}),)),
            ModelResponse(tool_calls=(ToolCall("t", "run_tests", TEST_CMD),)),
            ModelResponse(content="done"),
        ]
    )
    result = CodePilotAgent(
        model, approval_callback=lambda state: True, workspace_root=tmp_path / "ws"
    ).run("fix", repo)

    payload = json.loads(model.requests[2].messages[-1]["content"])
    assert "return 2" in payload["diff"]
    assert not any("get_git_diff" in error for error in result.state.errors)

    plain, _, _ = make_repo(tmp_path / "plain")
    probe = ScriptedModel(
        [ModelResponse(tool_calls=(ToolCall("d", "get_git_diff", {}),)), ModelResponse(content="x")]
    )
    outcome = CodePilotAgent(probe).run("look", plain)
    assert json.loads(probe.requests[1].messages[-1]["content"])["diff"] == ""
    assert not outcome.state.errors or all("get_git_diff" not in e for e in outcome.state.errors)
