import json

import pytest
from agent_shared import (
    ModelRequest,
    ModelResponse,
    OpenAICompatibleClient,
    ScriptedModel,
    Settings,
    ToolCall,
    TraceRecorder,
)


def test_settings_defaults_are_safe(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    monkeypatch.delenv("MODEL_PROVIDER", raising=False)
    monkeypatch.delenv("MODEL_BASE_URL", raising=False)
    monkeypatch.delenv("MODEL_NAME", raising=False)
    monkeypatch.delenv("MODEL_TIMEOUT_SECONDS", raising=False)
    settings = Settings.from_env()
    assert settings.model_provider == "openai_compatible"
    assert settings.model_api_key == ""
    assert settings.trace_enabled is True
    assert settings.model_timeout_seconds == 60


def test_settings_resolve_deepseek_defaults(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODEL_PROVIDER", "DeepSeek")
    monkeypatch.delenv("MODEL_BASE_URL", raising=False)
    monkeypatch.delenv("MODEL_NAME", raising=False)
    monkeypatch.setenv("MODEL_API_KEY", "test-key")

    settings = Settings.from_env()

    assert settings.model_provider == "deepseek"
    assert settings.model_base_url == "https://api.deepseek.com"
    assert settings.model_name == "deepseek-chat"


def test_settings_reject_invalid_model_timeout(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MODEL_TIMEOUT_SECONDS", "0")

    with pytest.raises(ValueError, match="positive number"):
        Settings.from_env()


def test_settings_reads_local_dotenv_without_overriding_process_env(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "MODEL_PROVIDER=deepseek\nMODEL_API_KEY=file-key\nMODEL_NAME=deepseek-chat\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("MODEL_PROVIDER", raising=False)
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    monkeypatch.delenv("MODEL_NAME", raising=False)

    settings = Settings.from_env(dotenv)

    assert settings.model_provider == "deepseek"
    assert settings.model_api_key == "file-key"
    assert settings.model_name == "deepseek-chat"

    monkeypatch.setenv("MODEL_API_KEY", "process-key")
    assert Settings.from_env(dotenv).model_api_key == "process-key"


def test_trace_recorder_keeps_structured_events():
    recorder = TraceRecorder()
    recorder.record("tool.completed", tool="search_code", result_count=2)
    events = recorder.events()
    assert events[0]["name"] == "tool.completed"
    assert events[0]["payload"]["result_count"] == 2


def test_trace_recorder_writes_jsonl(tmp_path):
    recorder = TraceRecorder()
    recorder.record("run.started", project="codepilot")
    recorder.record("run.completed", phase="completed")

    path = tmp_path / "traces" / "run.jsonl"
    recorder.write_jsonl(path)

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert '"name": "run.started"' in lines[0]
    assert '"phase": "completed"' in lines[1]


def test_scripted_model_records_requests_and_returns_response():
    response = ModelResponse(
        content="search first",
        tool_calls=(ToolCall("call-1", "search_code", {"query": "email"}),),
    )
    model = ScriptedModel([response])
    request = ModelRequest(messages=({"role": "user", "content": "fix email bug"},))

    assert model.complete(request) == response
    assert model.requests == [request]


def test_openai_compatible_response_decoding():
    response = OpenAICompatibleClient._decode_response(
        {
            "choices": [
                {
                    "message": {
                        "content": "done",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "function": {
                                    "name": "read_file",
                                    "arguments": '{"path":"user.py"}',
                                },
                            }
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
    )

    assert response.content == "done"
    assert response.tool_calls[0].arguments == {"path": "user.py"}
    assert response.input_tokens == 10


def test_deepseek_request_uses_compatible_endpoint_and_auth(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def read(self):
            return b'{"choices":[{"message":{"content":"ok"}}]}'

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr("agent_shared.llm.urlopen", fake_urlopen)
    client = OpenAICompatibleClient(
        base_url="https://api.deepseek.com",
        model="deepseek-chat",
        api_key="sk-test-only",
        timeout_seconds=12,
    )

    response = client.complete(
        ModelRequest(
            messages=({"role": "user", "content": "ping"},),
            response_format={"type": "json_object"},
        )
    )

    assert response.content == "ok"
    assert captured["request"].full_url == "https://api.deepseek.com/chat/completions"
    assert captured["request"].get_header("Authorization") == "Bearer sk-test-only"
    assert captured["timeout"] == 12
    assert b'"model": "deepseek-chat"' in captured["request"].data
    assert b'"response_format": {"type": "json_object"}' in captured["request"].data


def test_openai_compatible_client_validates_configuration():
    with pytest.raises(ValueError):
        OpenAICompatibleClient(base_url="", model="demo")


class _FakeHttpResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")


def _http_error(code: int, headers: dict | None = None):
    import io
    from email.message import Message
    from urllib.error import HTTPError

    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return HTTPError("http://model", code, "err", message, io.BytesIO(b"boom"))


def _client(sleeps: list, **kwargs) -> OpenAICompatibleClient:
    return OpenAICompatibleClient(
        base_url="http://model", model="m", sleep=sleeps.append, **kwargs
    )


_OK = {"choices": [{"message": {"content": "hi"}}]}


def test_client_retries_transient_errors_then_succeeds(monkeypatch):
    outcomes = [_http_error(503), _http_error(429, {"Retry-After": "3"}), _FakeHttpResponse(_OK)]

    def fake_urlopen(*args, **kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr("agent_shared.llm.urlopen", fake_urlopen)
    sleeps: list[float] = []

    response = _client(sleeps).complete(ModelRequest(messages=({"role": "user", "content": "x"},)))

    assert response.content == "hi"
    assert sleeps == [1.0, 3.0]  # exponential backoff, then Retry-After


def test_client_does_not_retry_client_errors(monkeypatch):
    calls = []

    def fake_urlopen(*args, **kwargs):
        calls.append(1)
        raise _http_error(400)

    monkeypatch.setattr("agent_shared.llm.urlopen", fake_urlopen)
    sleeps: list[float] = []

    with pytest.raises(RuntimeError, match="HTTP 400"):
        _client(sleeps).complete(ModelRequest(messages=()))
    assert len(calls) == 1 and sleeps == []


def test_client_gives_up_after_max_retries_and_caps_the_delay(monkeypatch):
    calls = []

    def fake_urlopen(*args, **kwargs):
        calls.append(1)
        raise _http_error(503, {"Retry-After": "999"})

    monkeypatch.setattr("agent_shared.llm.urlopen", fake_urlopen)
    sleeps: list[float] = []

    with pytest.raises(RuntimeError, match="HTTP 503"):
        _client(sleeps, max_retries=2, max_retry_backoff_seconds=20).complete(
            ModelRequest(messages=())
        )
    assert len(calls) == 3
    assert sleeps == [20, 20]


def test_client_reports_invalid_tool_arguments_instead_of_failing():
    data = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {"id": "c1", "function": {"name": "read_file", "arguments": "{oops"}},
                        {"id": "c2", "function": {"name": "read_file", "arguments": "[1]"}},
                        {"id": "c3", "function": {"name": "read_file", "arguments": '{"path": "a"}'}},
                    ],
                }
            }
        ]
    }

    calls = OpenAICompatibleClient._decode_response(data).tool_calls

    assert calls[0].parse_error and calls[0].raw_arguments == "{oops"
    assert calls[1].parse_error and calls[1].arguments == {}
    assert calls[2].parse_error is None and calls[2].arguments == {"path": "a"}
