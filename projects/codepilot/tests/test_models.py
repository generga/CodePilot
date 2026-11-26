import difflib
import json
import time
from pathlib import Path

import pytest
from agent_shared import (
    ModelResponse,
    OpenAICompatibleClient,
    ScriptedModel,
    Settings,
    ToolCall,
    load_model_profiles,
    profile_api_key,
)
from codepilot.agent import CodePilotAgent
from codepilot.api import ApiPrincipal, create_app
from codepilot.cli import build_model, main, resolve_profile
from codepilot.queue import InMemoryTaskQueue
from codepilot.session_store import SqliteApprovalSessionStore
from codepilot.task_manager import CodePilotTaskManager
from codepilot.worker import CodePilotWorker
from fastapi.testclient import TestClient

PROFILES = json.dumps(
    [
        {"name": "ds", "provider": "deepseek", "api_key_env": "DS_KEY"},
        {"name": "local", "base_url": "http://localhost:11434/v1", "model": "qwen", "timeout_seconds": 5},
    ]
)


def test_profiles_merge_the_env_default_with_extras():
    settings = Settings(model_base_url="http://x/v1", model_name="m", model_provider="openai_compatible")
    table = load_model_profiles(settings, raw=PROFILES)

    assert set(table) == {"default", "ds", "local"}
    assert table["ds"].base_url == "https://api.deepseek.com" and table["ds"].model_name == "deepseek-chat"
    assert table["local"].timeout_seconds == 5
    assert "api_key_env" not in table["ds"].public() and "DS_KEY" not in json.dumps(table["ds"].public())


@pytest.mark.parametrize(
    "raw",
    ["{not json", '[{"provider": "x"}]', '[{"name": "a"}]', '[{"name": "a", "base_url": "u", "model": "m", "timeout_seconds": 0}]', '"str"'],
)
def test_invalid_profiles_are_rejected(raw):
    with pytest.raises(ValueError):
        load_model_profiles(Settings(), raw=raw)


def test_profiles_can_come_from_a_file_and_keys_from_env_or_dotenv(tmp_path: Path, monkeypatch):
    file = tmp_path / "profiles.json"
    file.write_text(PROFILES, encoding="utf-8")
    table = load_model_profiles(Settings(), raw="", path=file)
    assert "ds" in table

    monkeypatch.delenv("DS_KEY", raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text("DS_KEY=from-dotenv\n", encoding="utf-8")
    assert profile_api_key(table["ds"], dotenv) == "from-dotenv"
    monkeypatch.setenv("DS_KEY", "from-env")
    assert profile_api_key(table["ds"], dotenv) == "from-env"


def test_cli_builds_a_client_for_a_named_profile(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MODEL_PROFILES", PROFILES)
    monkeypatch.setenv("DS_KEY", "k")
    monkeypatch.chdir(tmp_path)
    settings = Settings()

    client = build_model(settings, tmp_path, False, "local")
    assert isinstance(client, OpenAICompatibleClient)
    assert client._endpoint == "http://localhost:11434/v1/chat/completions" and client._model == "qwen"

    monkeypatch.delenv("DS_KEY")
    with pytest.raises(ValueError, match="DS_KEY"):
        build_model(settings, tmp_path, False, "ds")
    with pytest.raises(ValueError, match="unknown model profile"):
        resolve_profile(settings, "nope")


def test_cli_lists_profiles(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("MODEL_PROFILES", PROFILES)
    monkeypatch.chdir(tmp_path)
    assert main(["--list-models"]) == 0
    out = capsys.readouterr().out
    assert "ds\tdeepseek\tdeepseek-chat" in out and "local" in out


# ------------------------------------------------------------------ API


def make_patch(before, after):
    return "".join(
        difflib.unified_diff(
            before.splitlines(True), after.splitlines(True), fromfile="a/s.py", tofile="b/s.py"
        )
    )


def wait_for(client, task_id, status, token="dev"):
    deadline = time.monotonic() + 10
    body = {}
    while time.monotonic() < deadline:
        body = client.get(f"/v1/tasks/{task_id}", headers={"X-API-Key": token}).json()
        if body["status"] == status:
            return body
        time.sleep(0.02)
    raise AssertionError(body)


def build(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "s.py").write_bytes(b"x = 1\n")
    used: list[str | None] = []
    patch = make_patch("x = 1\n", "x = 2\n")

    def factory(r, profile=None):
        used.append(profile)
        return CodePilotAgent(
            ScriptedModel(
                [
                    ModelResponse(
                        tool_calls=(ToolCall("p", "propose_patch", {"patch": patch, "paths": ["s.py"]}),)
                    ),
                    ModelResponse(content="stop"),
                ]
            ),
            session_store=store,
        )

    store = SqliteApprovalSessionStore(tmp_path / "s.sqlite3")
    manager = CodePilotTaskManager(max_workers=1, store=store)
    app = create_app(
        factory,
        store,
        allowed_repo_roots=[repo],
        api_keys={
            "dev": ApiPrincipal("alice", frozenset({"developer"})),
            "rev": ApiPrincipal("bob", frozenset({"reviewer"})),
        },
        task_manager=manager,
        model_profiles=[
            {"name": "default", "provider": "deepseek", "model": "deepseek-chat"},
            {"name": "fast", "provider": "openai_compatible", "model": "small"},
        ],
        default_model="default",
    )
    return TestClient(app), manager, repo, used


def submit(client, repo, key, **extra):
    return client.post(
        "/v1/tasks",
        json={"issue": "fix", "repo_path": str(repo), **extra},
        headers={"X-API-Key": "dev", "Idempotency-Key": key},
    )


def test_api_lists_models_without_secrets(tmp_path: Path):
    client, manager, _, _ = build(tmp_path)
    try:
        body = client.get("/v1/models", headers={"X-API-Key": "dev"}).json()
        assert [m["name"] for m in body["models"]] == ["default", "fast"]
        assert body["default"] == "default"
        assert client.get("/v1/models").status_code == 401
    finally:
        manager.shutdown()


def test_task_runs_with_the_selected_model_and_keeps_it_across_approval_and_retry(tmp_path: Path):
    client, manager, repo, used = build(tmp_path)
    try:
        assert submit(client, repo, "bad", model="ghost").status_code == 400
        task = submit(client, repo, "k1", model="fast").json()
        assert task["model_profile"] == "fast"
        waiting = wait_for(client, task["task_id"], "waiting_approval")
        assert used == ["fast"]

        client.post(
            f"/v1/approval-sessions/{waiting['session_id']}/decision",
            json={"decision": "reject"},
            headers={"X-API-Key": "rev", "Idempotency-Key": "d1"},
        )
        failed = wait_for(client, task["task_id"], "failed")
        assert used == ["fast", "fast"]  # approval continuation used the same model

        retry = client.post(
            f"/v1/tasks/{failed['task_id']}/retry",
            headers={"X-API-Key": "dev", "Idempotency-Key": "r1"},
        ).json()
        assert retry["model_profile"] == "fast"
        wait_for(client, retry["task_id"], "waiting_approval")
        assert used[-1] == "fast"

        plain = submit(client, repo, "k2").json()
        assert plain["model_profile"] is None
        wait_for(client, plain["task_id"], "waiting_approval")
        assert used[-1] is None
    finally:
        manager.shutdown()


def test_same_idempotency_key_with_a_different_model_conflicts(tmp_path: Path):
    client, manager, repo, _ = build(tmp_path)
    try:
        assert submit(client, repo, "same", model="fast").status_code == 202
        assert submit(client, repo, "same", model="default").status_code == 409
    finally:
        manager.shutdown()


def test_worker_passes_the_task_model_to_the_agent_factory(tmp_path: Path):
    store = SqliteApprovalSessionStore(tmp_path / "w.sqlite3")
    queue = InMemoryTaskQueue()
    manager = CodePilotTaskManager(store=store, queue=queue)
    seen = []

    def factory(repo, profile=None):
        seen.append(profile)
        return CodePilotAgent(ScriptedModel([ModelResponse(content="x")]), session_store=store)

    worker = CodePilotWorker(queue=queue, task_manager=manager, agent_factory=factory)
    try:
        manager.submit(issue="a", repo_path=tmp_path, created_by="alice", model_profile="fast")
        manager.submit(issue="b", repo_path=tmp_path, created_by="alice")
        worker.run_once(count=2, block_ms=0)
        assert seen == ["fast", None]
    finally:
        manager.shutdown()
