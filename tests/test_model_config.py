"""Model provider configuration and requests use isolated files and transport."""
import asyncio
import json
import os

import httpx

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.model import CourseModel, ModelError, OpenCodeModel, load_model
from test_runtime import wait_for_terminal
from test_teams import sample


@pytest.fixture(autouse=True)
def clear_course_environment(monkeypatch):
    for name in ("COURSE_API_BASE_URL", "COURSE_API_MODEL", "COURSE_API_KEY", "COLLABORATION_MODEL_MODE",
                 "DEEPSEEK_API_KEY", "OPENCODE_API_KEY"):
        monkeypatch.delenv(name, raising=False)


class RecordingModel(CourseModel):
    def __init__(self, base_url, model, api_key, **kwargs):
        self.values = (base_url, model, api_key)


def test_opencode_retry_preserves_session_and_payload():
    async def check():
        requests = []

        def respond(request):
            requests.append((request.headers.get('x-opencode-session'), json.loads(request.content)))
            if len(requests) == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]})

        model = OpenCodeModel('https://example.invalid', 'deepseek-v4.1-flash', 'test-key')
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            reply = await model.complete_for_session([{'role': 'user', 'content': 'hello'}], [], session_id='test-session')
            assert reply['content'] == 'ok'
            assert len(requests) == 2
            assert requests[0] == requests[1]
            assert requests[0][0].startswith('ses_')
            assert requests[0][1]['thinking'] == {'type': 'enabled'}
            assert requests[0][1]['reasoning_effort'] == 'max'
        finally:
            await model.aclose()
    asyncio.run(check())


def test_dotenv_bom_literal_values_and_no_environment_mutation(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        'COURSE_API_BASE_URL=https://example.invalid/v1\n'
        'COURSE_API_MODEL=course-model\n'
        'COURSE_API_KEY=${DO_NOT_EXPAND}\n',
        encoding="utf-8-sig",
    )
    monkeypatch.setattr("collaboration_runtime.model.PROJECT_ENV", env_file)
    model = RecordingModel.from_env()
    assert model.values == ("https://example.invalid/v1", "course-model", "${DO_NOT_EXPAND}")
    assert all(name not in os.environ for name in ("COURSE_API_BASE_URL", "COURSE_API_MODEL", "COURSE_API_KEY"))


def test_process_environment_takes_precedence(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "COURSE_API_BASE_URL=https://file.invalid\nCOURSE_API_MODEL=file-model\nCOURSE_API_KEY=file-key\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("COURSE_API_MODEL", "environment-model")
    monkeypatch.setenv("COURSE_API_KEY", "environment-key")
    model = RecordingModel.from_env(env_file)
    assert model.values == ("https://file.invalid", "environment-model", "environment-key")
    assert "COURSE_API_BASE_URL" not in os.environ


def test_missing_key_reports_configuration_error(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("COURSE_API_BASE_URL=https://example.invalid\nCOURSE_API_MODEL=course-model\n", encoding="utf-8")
    with pytest.raises(ModelError, match="COURSE_API_KEY"):
        CourseModel.from_env(env_file)


def test_mode_is_explicit_and_process_override_wins(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("COLLABORATION_MODEL_MODE=mock\n", encoding="utf-8")
    model = load_model(env_file)
    assert model.identity == {"mode": "mock", "endpoint": None, "model": "offline-mock"}
    assert "离线" in asyncio.run(model.complete([], []))["content"]
    bootstrap = asyncio.run(model.complete([], [{"function": {"name": "finish_team_setup"}}]))
    assert bootstrap["tool_calls"][0]["function"]["name"] == "finish_team_setup"
    asyncio.run(model.aclose())
    assert "COLLABORATION_MODEL_MODE" not in os.environ
    monkeypatch.setenv("COLLABORATION_MODEL_MODE", "course")
    with pytest.raises(ModelError, match="COURSE_API_KEY"):
        load_model(env_file)
    monkeypatch.setenv("COLLABORATION_MODEL_MODE", "invalid")
    with pytest.raises(ModelError, match="COLLABORATION_MODEL_MODE"):
        load_model(env_file)


def test_course_identity_and_auth_failure_do_not_fallback(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("COURSE_API_BASE_URL=https://example.invalid/v1\nCOURSE_API_MODEL=course-model\nCOURSE_API_KEY=test-secret\n", encoding="utf-8")

    async def check():
        model = load_model(env_file)
        assert model.identity == {"mode": "course", "endpoint": "https://example.invalid", "model": "course-model"}
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(401, text="test-secret")))
        try:
            with pytest.raises(ModelError, match="401") as error:
                await model.complete([], [])
            assert "test-secret" not in str(error.value)
            assert model.identity["mode"] == "course"
        finally:
            await model.aclose()
    asyncio.run(check())


@pytest.mark.parametrize(("provider", "url", "model_id", "key_name"), [
    ("deepseek", "https://api.deepseek.com/chat/completions", "deepseek-v4-pro", "DEEPSEEK_API_KEY"),
    ("opencode", "https://opencode.ai/inference/go/openai/v1/chat/completions", "deepseek-v4.1-flash", "OPENCODE_API_KEY"),
])
def test_provider_config_routes_the_runtime_tool_loop(tmp_path, monkeypatch, provider, url, model_id, key_name):
    env_file = tmp_path / ".env"
    env_file.write_text(f"COLLABORATION_MODEL_MODE=course\nCOURSE_API_KEY=course-secret\n{key_name}=provider-key\n",
                        encoding="utf-8")
    (tmp_path / "llm.toml").write_text(
        f'provider = "{provider}"\n[{provider}]\nmodel = "{model_id}"\n[runtime]\nmax_steps = 7\n',
        encoding="utf-8-sig",
    )
    monkeypatch.setattr("collaboration_runtime.model.PROJECT_ENV", env_file)
    monkeypatch.setattr("collaboration_runtime.search.PROJECT_ENV", env_file)
    monkeypatch.setenv("COURSE_SEARCH_URL", "")
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    if provider == "opencode":
        monkeypatch.setenv(key_name, "environment-key")
    requests = []

    def respond(request):
        payload = json.loads(request.content)
        requests.append((request, payload))
        if len(requests) == 4:
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "bootstrap-1", "type": "function", "function": {
                    "name": "finish_team_setup", "arguments": '{"role_id":"lead","reason":"Coordinates work"}',
                },
            }]}
        elif len(requests) == 1:
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "tool-1", "type": "function", "function": {
                    "name": "run_command", "arguments": '{"command":"echo hello"}',
                },
            }]}
            if provider == "opencode":
                message["reasoning_content"] = "test-reasoning"
        else:
            message = {"role": "assistant", "content": "Finished"}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    class Sandbox:
        def prepare(self, workspace_id):
            pass

        def run(self, *args, **kwargs):
            return {"exit_code": 0, "stdout": "tool-result", "stderr": ""}

    client_factory = httpx.AsyncClient
    monkeypatch.setattr("collaboration_runtime.model.httpx.AsyncClient", lambda **kwargs: client_factory(
        transport=httpx.MockTransport(respond), **kwargs))
    app = create_app(sandbox=Sandbox(), state_dir=tmp_path / "state", operator_token="test-operator-token")
    with TestClient(app, headers={"Authorization": "Bearer test-operator-token"}) as client:
        assert app.state.runtime.max_steps == 7
        for role in ("developer", "tester"):
            started = client.post(f"/v1/sessions/{role}/turns", json={"text": "Try the model"})
            assert started.status_code == 202
            turn_id = started.json()["turn_id"]
            result = wait_for_terminal(client, role, turn_id)
            assert result["status"] == "completed", result
            events = client.get(f"/v1/sessions/{role}/turns/{turn_id}/events").text
            assert f'"mode":"{provider}"' in events.replace(" ", "")
            assert "provider-key" not in events and "environment-key" not in events
        team = client.post("/v1/teams", json={"request_id": "provider-bootstrap",
                                             "roster": sample("scenario_1_software_engineering 2")})
        assert team.status_code == 201, team.text
        assert team.json()["lead_reason"] == "Coordinates work"

    assert len(requests) == 4
    expected_key = "environment-key" if provider == "opencode" else "provider-key"
    for request, payload in requests:
        assert str(request.url) == url
        assert payload["model"] == model_id
        if provider == "opencode":
            assert payload["thinking"] == {"type": "enabled"}
            assert payload["reasoning_effort"] == "max"
        else:
            assert payload["thinking"] == {"type": "disabled"}
            assert "reasoning_effort" not in payload
        assert request.headers["Authorization"] == f"Bearer {expected_key}"
    assert any(tool["function"]["name"] == "run_command" for tool in requests[0][1]["tools"])
    tool_message, = [message for message in requests[1][1]["messages"] if message["role"] == "tool"]
    assert tool_message["tool_call_id"] == "tool-1"
    assert json.loads(tool_message["content"])["result"]["stdout"] == "tool-result"
    sessions = [request.headers.get("x-opencode-session") for request, _ in requests]
    if provider == "opencode":
        assistant, = [message for message in requests[1][1]["messages"] if message["role"] == "assistant"]
        assert assistant["reasoning_content"] == "test-reasoning"
        assert all(sessions) and sessions[0] == sessions[1] and len(set(sessions)) == 3
        assert all(request.headers["user-agent"].startswith("multi-agent-collaboration/") for request, _ in requests)
    else:
        assert sessions == [None] * 4


def test_provider_key_does_not_fall_back_to_hkgai(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("COURSE_API_KEY=course-secret\n", encoding="utf-8")
    (tmp_path / "llm.toml").write_text('provider = "deepseek"\n', encoding="utf-8")
    with pytest.raises(ModelError, match="DEEPSEEK_API_KEY") as error:
        load_model(env_file)
    assert "course-secret" not in str(error.value)


@pytest.mark.parametrize(("config", "error"), [
    ('provider = "unknown-provider"', "provider"),
    ('provider = ["deepseek"]', "provider"),
    ('provider = "deepseek"\n[deepseek]\nmodel = " "', "deepseek.model"),
    ('provider = "deepseek"\n[deepseek]\napi_key = "do-not-log"', "llm.toml"),
    ('provider = "do-not-log', "llm.toml"),
])
def test_invalid_llm_config_fails_without_exposing_values(tmp_path, config, error):
    env_file = tmp_path / ".env"
    env_file.write_text("COURSE_API_BASE_URL=https://example.invalid/v1\nCOURSE_API_MODEL=course-model\n"
                        "COURSE_API_KEY=course-secret\n", encoding="utf-8")
    (tmp_path / "llm.toml").write_text(config, encoding="utf-8")
    with pytest.raises(ModelError, match=error) as failure:
        load_model(env_file)
    assert "do-not-log" not in str(failure.value)


def test_explicit_mock_mode_does_not_require_selected_provider_key(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("COLLABORATION_MODEL_MODE=mock\n", encoding="utf-8")
    (tmp_path / "llm.toml").write_text('provider = "opencode"\n', encoding="utf-8")
    assert load_model(env_file).identity["mode"] == "mock"


@pytest.mark.parametrize(("config", "expected"), [
    (None, 20),
    ('provider = "opencode"\n', 20),
    ('[runtime]\nmax_steps = 5\n', 5),
])
def test_mock_runtime_step_limit_from_config(tmp_path, monkeypatch, config, expected):
    monkeypatch.setenv("COLLABORATION_MODEL_MODE", "mock")
    monkeypatch.setattr("collaboration_runtime.model.PROJECT_ENV", tmp_path / ".env")
    if config is not None:
        (tmp_path / "llm.toml").write_text(config, encoding="utf-8")
    app = create_app(sandbox=object(), search=object(), state_dir=tmp_path / "state",
                     operator_token="test-operator-token", schedule=False)
    with TestClient(app):
        assert app.state.runtime.max_steps == expected


@pytest.mark.parametrize("value", ["0", "-1", "2.5", '"20"', "true"])
def test_invalid_runtime_step_limit_rejects_startup(tmp_path, monkeypatch, value):
    monkeypatch.setenv("COLLABORATION_MODEL_MODE", "mock")
    monkeypatch.setattr("collaboration_runtime.model.PROJECT_ENV", tmp_path / ".env")
    (tmp_path / "llm.toml").write_text(f"[runtime]\nmax_steps = {value}\n", encoding="utf-8")
    app = create_app(state_dir=tmp_path / "state")
    with pytest.raises(ValueError, match=r"runtime\.max_steps must be a positive integer"), TestClient(app):
        pytest.fail("The service started with an invalid step limit")


def test_course_timeout_from_environment_and_validation(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("COURSE_API_BASE_URL=https://example.invalid\nCOURSE_API_MODEL=m\nCOURSE_API_KEY=k\nCOURSE_API_TIMEOUT=90\n", encoding="utf-8")
    monkeypatch.setenv("COURSE_API_TIMEOUT", "12.5")
    model = CourseModel.from_env(env_file)
    assert model._client.timeout.read == 12.5
    asyncio.run(model.aclose())
    monkeypatch.setenv("COURSE_API_TIMEOUT", "nan")
    with pytest.raises(ModelError, match="COURSE_API_TIMEOUT"):
        CourseModel.from_env(env_file)


def test_request_diagnostics_are_correlated_and_exclude_content(caplog):
    import logging
    from collaboration_runtime.model import model_request_context

    async def run():
        model = CourseModel("https://example.invalid", "m", "secret")
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "private response"}}],
            "usage": {"prompt_tokens": 10, "total_tokens": 12, "prompt_tokens_details": {"cached_tokens": 3}, "completion_tokens_details": {"reasoning_tokens": 1}, "private": "secret"},
        })))
        token = model_request_context.set({"goal_id": "g", "turn_id": "t"})
        try:
            await model.complete([{"role": "user", "content": "private prompt"}], [])
        finally:
            model_request_context.reset(token)
            await model.aclose()

    with caplog.at_level(logging.INFO, logger="collaboration_runtime.model"):
        asyncio.run(run())
    record = next(r for r in caplog.records if r.message == "Course model request attempt")
    assert (record.goal_id, record.turn_id, record.attempt, record.status, record.http_status) == ("g", "t", 1, "success", 200)
    assert record.duration_ms >= 0
    assert record.usage == {"prompt_tokens": 10, "total_tokens": 12, "cached_tokens": 3, "reasoning_tokens": 1}
    assert "private" not in str(record.__dict__) and "secret" not in str(record.__dict__)

@pytest.mark.parametrize(("mode", "model_id", "thinking", "effort"), [
    ("opencode", "deepseek-v4.1-flash", {"type": "enabled"}, "max"),
    ("opencode", "deepseek-v4.1-flash-other", {"type": "disabled"}, None),
    ("opencode", "other-model", None, None),
    ("deepseek", "deepseek-v4.1-flash", {"type": "disabled"}, None),
    ("course", "deepseek-v4.1-flash", None, None),
])
def test_thinking_selection_is_scoped_to_exact_route(mode, model_id, thinking, effort):
    from collaboration_runtime.model import ChatCompletionsModel

    async def check():
        payloads = []
        def respond(request):
            payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
        model = ChatCompletionsModel("https://example.invalid", model_id, "key", mode=mode)
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            await model.complete([{"role": "user", "content": "hello"}], [])
            assert payloads[0].get("thinking") == thinking
            assert payloads[0].get("reasoning_effort") == effort
        finally:
            await model.aclose()
    asyncio.run(check())


def test_compacted_tool_exchange_replays_reasoning_to_opencode():
    from collaboration_runtime.context_window import bounded_messages
    system = {"role": "system", "content": "system"}
    decision = {"role": "assistant", "content": None, "reasoning_content": "reasoning survives",
                "tool_calls": [{"id": "call-1", "type": "function", "function": {
                    "name": "lookup", "arguments": "{}"}}]}
    current = [{"role": "user", "content": "question"}, decision,
               {"role": "tool", "tool_call_id": "call-1", "content": "x" * 4000}]
    compacted = bounded_messages(system, [], current, 2000, None)
    assert len(compacted[-1]["content"]) < 4000

    async def check():
        payloads = []
        def respond(request):
            payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
        model = OpenCodeModel("https://example.invalid", "deepseek-v4.1-flash", "key")
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            await model.complete(compacted, [])
            assert payloads[0]["messages"][-2]["reasoning_content"] == "reasoning survives"
            assert payloads[0]["messages"][-1]["tool_call_id"] == "call-1"
        finally:
            await model.aclose()
    asyncio.run(check())


def test_decision_budget_caps_retries_and_preserves_first_attempt(caplog):
    import logging
    from collaboration_runtime.model import ModelUnavailable

    async def run():
        calls = []
        async def respond(request):
            calls.append(asyncio.get_running_loop().time())
            if len(calls) == 1:
                await asyncio.sleep(0.08)
                raise httpx.ReadTimeout('first attempt')
            await asyncio.sleep(1)
            return httpx.Response(200)

        model = CourseModel('https://example.invalid', 'm', 'key', timeout=0.1, decision_timeout=0.7)
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        start = asyncio.get_running_loop().time()
        try:
            with pytest.raises(ModelUnavailable, match='decision timed out'):
                await model.complete([], [])
            elapsed = asyncio.get_running_loop().time() - start
            assert len(calls) == 2
            assert calls[1] - calls[0] >= 0.08
            assert 0.65 <= elapsed < 1.5
        finally:
            await model.aclose()

    with caplog.at_level(logging.INFO, logger='collaboration_runtime.model'):
        asyncio.run(run())
    records = [r for r in caplog.records if r.message == 'Course model request attempt']
    assert [r.status for r in records] == ['timeout', 'decision_timeout']
    assert records[-1].decision_timeout_ms == 700
    assert records[-1].decision_remaining_ms == 0


def test_cancelled_request_does_not_report_provider_error(caplog):
    import logging

    async def run():
        started = asyncio.Event()

        async def respond(request):
            started.set()
            await asyncio.Future()

        model = CourseModel('https://example.invalid', 'm', 'key')
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            request = asyncio.create_task(model.complete([], []))
            await started.wait()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        finally:
            await model.aclose()

    with caplog.at_level(logging.INFO, logger='collaboration_runtime.model'):
        asyncio.run(run())
    records = [r for r in caplog.records if r.message == 'Course model request attempt']
    assert [(r.status, r.http_status) for r in records] == [('cancelled', None)]


def test_decision_timeout_configuration_and_default(tmp_path, monkeypatch):
    env_file = tmp_path / '.env'
    env_file.write_text('COURSE_API_BASE_URL=https://example.invalid\nCOURSE_API_MODEL=m\nCOURSE_API_KEY=k\nCOURSE_API_TIMEOUT=300\nCOURSE_MODEL_DECISION_TIMEOUT=350\n', encoding='utf-8')
    monkeypatch.delenv('COURSE_MODEL_DECISION_TIMEOUT', raising=False)
    monkeypatch.delenv('COURSE_API_TIMEOUT', raising=False)
    model = CourseModel.from_env(env_file)
    assert model._decision_timeout == 350
    asyncio.run(model.aclose())
    monkeypatch.setenv('COURSE_MODEL_DECISION_TIMEOUT', '400')
    model = CourseModel.from_env(env_file)
    assert model._decision_timeout == 400
    asyncio.run(model.aclose())
    monkeypatch.setenv('COURSE_MODEL_DECISION_TIMEOUT', 'nan')
    with pytest.raises(ModelError, match='COURSE_MODEL_DECISION_TIMEOUT'):
        CourseModel.from_env(env_file)
    model = CourseModel('https://example.invalid', 'm', 'key', timeout=300)
    assert model._decision_timeout == 300
    asyncio.run(model.aclose())
