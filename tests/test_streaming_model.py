"""Transport-level tests exercise the public model API with a real HTTPX byte stream."""
import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest

from collaboration_runtime.model import (
    ContextOverflow, ModelError, ModelPaused, ModelUnavailable, OpenCodeModel, load_model, model_request_context,
)
from collaboration_runtime.telemetry import safe_attempt


def event(delta=None, *, end=None, **metadata):
    choices = [] if delta is None and end is None else [
        {"index": 0, "delta": delta or {}, "finish_reason": end}
    ]
    data = json.dumps({"choices": choices, **metadata}, ensure_ascii=False)
    return f"data: {data}\r\n\r\n".encode()


def call(i, part, *, name=None, id=None):
    function = {"arguments": part}
    if name is not None:
        function["name"] = name
    fragment = {"index": i, "function": function}
    if id is not None:
        fragment.update(id=id, type="function")
    return fragment


DONE = b"data: [DONE]\n\n"
TEXT = event({"content": "done"}, end="stop") + DONE


class Stream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            if callable(chunk):
                await chunk()
            else:
                yield chunk

    async def aclose(self):
        self.closed = True


@asynccontextmanager
async def client(*chunks, response=None, configured=None, profile="work", context=None, **options):
    service = configured or OpenCodeModel("https://example.invalid", "deepseek-v4.1-flash", "private", **options)
    await service._client.aclose()
    requests, attempts, activity = [], [], []
    stream = Stream(chunks)

    async def serve(request):
        requests.append(request)
        if response is not None:
            return response
        return httpx.Response(200, stream=stream, headers={"Content-Type": "text/event-stream; charset=utf-8"})

    service._client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    token = model_request_context.set({"profile": profile, "record_attempt": attempts.append,
                                       "record_activity": activity.append, **(context or {})})
    try:
        yield service, requests, attempts, stream, activity
    finally:
        model_request_context.reset(token)
        await service.aclose()


def test_real_stream_splits_utf8_interleaves_calls_and_keeps_private_fields_out_of_metrics():
    async def check():
        start = event({"role": "assistant", "reasoning_content": "私有"})
        cut = start.index("私".encode()) + 1
        chunks = [
            b": keep-alive\n\n", start[:cut], start[cut:],
            event({"reasoning_content": "思考"}) + event({"content": "先"}),
            event({"content": "查", "tool_calls": [call(0, '{"file":', name="read_", id="a"),
                                                      call(1, "{", name="list", id="b")]}),
            event({"tool_calls": [call(1, "}"), call(0, '"a"}', name="file")]}),
            event(end="tool_calls"),
            event(usage={"total_tokens": 54, "prompt_tokens": 10, "completion_tokens": 44,
                         "completion_tokens_details": {"reasoning_tokens": 18}, "private": "ignored"}),
            DONE,
        ]
        async with client(*chunks) as (model, sent, attempts, stream, activity):
            reply = await model.complete([{"role": "user", "content": "test"}], [])
            payload = json.loads(sent[0].content)
            assert payload["stream"] and payload["stream_options"] == {"include_usage": True}
            assert payload["reasoning_effort"] == "max"
            assert sent[0].headers["x-opencode-session"].startswith("ses_")
            assert reply == {"role": "assistant", "reasoning_content": "私有思考", "content": "先查",
                             "tool_calls": [
                                 {"type": "function", "id": "a", "function": {"name": "read_file",
                                  "arguments": '{"file":"a"}'}},
                                 {"type": "function", "id": "b", "function": {"name": "list", "arguments": "{}"}},
                             ]}
            assert stream.closed
            assert len(attempts) == 1
            assert attempts[0]["usage"] == {"total_tokens": 54, "prompt_tokens": 10, "completion_tokens": 44,
                                             "reasoning_tokens": 18}
            assert "私有" not in str(attempts + activity) and "read_file" not in str(attempts + activity)
    asyncio.run(check())


@pytest.mark.parametrize("chunks", [
    [event({"reasoning_content": "private"})],
    [event({"content": "private"}), DONE],
    [event({"content": "private"}, end="length"), DONE],
    [event({"content": "private"}, end="stop")],
    [event({"content": "private"}), b"data: broken\n\n", DONE],
    [event({"tool_calls": [call(0, '{"x":', name="write", id="a")]}, end="tool_calls"), DONE],
    [event({"tool_calls": [call(0, "{}", name="a", id="a"), call(1, "{}", name="b", id="a")]},
           end="tool_calls"), DONE],
    [event({"tool_calls": [call(1, "{}", name="write", id="a")]}, end="tool_calls"), DONE],
    [event({"tool_calls": [call(0, "{}", name="write", id="a")]}, end="stop"), DONE],
    [event({"tool_calls": [call(0, "{", name="write", id="a")]}), httpx.ReadError("private")],
    [event({"reasoning_content": "private"}), b'data: {"error":{"message":"private"}}\r\n\r\n', DONE],
])
def test_incomplete_or_invalid_stream_is_never_committed_or_retried_inline(chunks):
    async def check():
        async with client(*chunks) as (model, sent, attempts, stream, _):
            with pytest.raises(ModelUnavailable) as exc:
                await model.complete([], [])
            assert "private" not in str(exc.value) + str(attempts)
            assert stream.closed and len(sent) == 1
            assert attempts[0]["status"] == "stream_error"
    asyncio.run(check())


def test_json_response_from_proxy_still_works_without_resending():
    async def check():
        response = httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
        async with client(response=response) as (model, sent, *_):
            assert (await model.complete([], []))["content"] == "ok"
            assert len(sent) == 1 and json.loads(sent[0].content).get("stream") is True
    asyncio.run(check())


@pytest.mark.parametrize("code,exception", [(402, ModelPaused), (429, ModelUnavailable), (400, ContextOverflow)])
def test_http_failures_remain_distinct(code, exception):
    async def check():
        response = httpx.Response(code, json={"error": {"code": "context_length_exceeded", "message": "private"}},
                                  headers={"Retry-After": "17"})
        async with client(response=response) as (model, sent, attempts, *_):
            with pytest.raises(exception) as exc:
                await model.complete([], [])
            assert len(sent) == 1 and attempts[0]["http_status"] == code
            assert "private" not in str(exc.value)
            if code == 429:
                assert attempts[0]["retry_after_seconds"] == 17
            if code == 402:
                assert model.paused_reason
    asyncio.run(check())


@pytest.mark.parametrize("profile", [None, "coordination", "compaction"])
def test_other_profiles_keep_short_nonstream_budgets(profile):
    async def check():
        response = httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
        async with client(profile=profile, response=response) as (model, sent, attempts, *_):
            await model.complete([], [])
            assert not json.loads(sent[0].content).get("stream")
            assert attempts[0]["decision_timeout_ms"] == {None: 240000, "coordination": 90000, "compaction": 30000}[profile]
    asyncio.run(check())


def test_stream_off_and_override_timeouts(tmp_path):
    env = tmp_path / ".env"
    env.write_text("OPENCODE_API_KEY=dummy\n", encoding="utf8")
    config = {"provider": "opencode", "stream": {"enabled": False}}
    async def check():
        response = httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
        async with client(configured=load_model(env, config=config), response=response) as (model, sent, attempts, *_):
            await model.complete([], [])
            assert not json.loads(sent[0].content).get("stream")
            assert attempts[0]["decision_timeout_ms"] == 240000
        config["stream"] = {"enabled": True, "first_output_seconds": 9, "idle_seconds": 11,
                            "connect_seconds": 3, "write_seconds": 4, "max_output_tokens": 750}
        async with client(TEXT, configured=load_model(env, config=config)) as (model, sent, attempts, _, activity):
            await model.complete([], [])
            assert json.loads(sent[0].content)["max_tokens"] == 750
            assert activity[0]["idle_timeout_seconds"] == 9 and activity[-1]["idle_timeout_seconds"] == 11
            assert sent[0].extensions["timeout"]["connect"] == 3
            assert sent[0].extensions["timeout"]["write"] == 4
    asyncio.run(check())


@pytest.mark.parametrize("settings", [{"enabled": 1}, {"bad": 3}, {"idle_seconds": -1},
                                      {"max_output_tokens": True}, {"connect_seconds": float("inf")}])
def test_invalid_stream_settings_are_rejected(tmp_path, settings):
    with pytest.raises(ModelError, match="stream"):
        load_model(tmp_path / ".env", config={"provider": "opencode", "stream": settings})


def test_ten_minute_decision_with_progress_renews_idle_including_tool_fragments(monkeypatch):
    async def check():
        loop = asyncio.get_running_loop()
        now = loop.time()
        def after(seconds):
            async def move():
                nonlocal now
                now += seconds
            return move
        async with client(after(179), event({"reasoning_content": "private"}),
                          after(179), event({"content": "ok"}), after(179),
                          event({"tool_calls": [call(0, "{", name="check", id="a")]}),
                          after(179), event({"tool_calls": [call(0, "}")]}),
                          after(10), event(end="tool_calls"), DONE) as (model, sent, attempts, _, activity):
            with monkeypatch.context() as mp:
                mp.setattr(loop, "time", lambda: now)
                reply = await model.complete([], [])
            assert reply["tool_calls"][0]["function"]["arguments"] == "{}"
            assert not attempts[0].get("decision_timeout_ms")
            assert sent[0].extensions["timeout"]["connect"] == 15
            assert sent[0].extensions["timeout"]["write"] == 30
            assert [entry["phase"] for entry in activity] == ["waiting", "reasoning", "answer", "tool", "tool"]
            metrics = safe_attempt(attempts[0])
            assert metrics["streamed"] is True
            assert metrics["first_output_ms"] == 179000 and metrics["max_silence_ms"] == 179000
            assert metrics["first_tool_ms"] == 537000 and metrics["first_answer_ms"] == 358000
            assert metrics["duration_ms"] >= 726000
            assert "private" not in repr(activity) + repr(metrics)
    asyncio.run(check())


@pytest.mark.parametrize("idle", [False, True])
def test_heartbeat_and_metadata_cannot_postpone_first_or_idle_timeout(idle, monkeypatch):
    async def check():
        loop = asyncio.get_running_loop()
        now = loop.time()
        async def gap():
            nonlocal now
            now += 90
        chunks = [event({"reasoning_content": "private"})] if idle else []
        async with client(*chunks, gap, b": ping\n\n", event({"role": "assistant"}),
                          event({"content": ""}), event(usage={"total_tokens": 5}), gap,
                          TEXT) as (model, sent, attempts, stream, activity):
            with monkeypatch.context() as mp:
                mp.setattr(loop, "time", lambda: now)
                with pytest.raises(ModelUnavailable, match="request timed out"):
                    await model.complete([], [])
            assert stream.closed and len(sent) == 1
            metrics = safe_attempt(attempts[0])
            assert metrics["outcome"] == "timeout"
            assert metrics["timeout_phase"] == ("idle" if idle else "first_output")
            assert "private" not in repr(metrics) + repr(activity)
    asyncio.run(check())


@pytest.mark.parametrize("delay", ["headers", "body", "goal", "explicit"])
def test_wall_clock_guard_closes_waiting_stream_even_with_no_bytes(delay):
    async def check():
        async def stall():
            await asyncio.sleep(1)
        context = {"decision_budget": 0.04} if delay == "goal" else {}
        options = {"decision_timeout": 0.04} if delay == "explicit" else {"timeout": .06}
        async with client(event({"reasoning_content": "x"}), stall, TEXT, context=context,
                          **options) as (model, sent, attempts, stream, _):
            if delay == "headers":
                model._client.event_hooks["request"].append(lambda _: stall())
            with pytest.raises(ModelUnavailable):
                await asyncio.wait_for(model.complete([], []), .6)
            if delay != "headers":
                assert stream.closed
            assert len(attempts) == 1
            if delay in ("goal", "explicit"):
                assert attempts[0]["status"] == "decision_timeout"
            else:
                assert attempts[0]["timeout_phase"] == ("first_output" if delay == "headers" else "idle")
    asyncio.run(check())


def test_cancel_mid_call_closes_transport_and_does_not_retry():
    async def check():
        started = asyncio.Event()
        async def wait():
            started.set()
            await asyncio.Event().wait()
        async with client(event({"tool_calls": [call(0, "{", name="write", id="a")]}),
                          wait) as (model, sent, attempts, stream, _):
            task = asyncio.create_task(model.complete([], []))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert stream.closed and len(sent) == 1 and attempts[0]["status"] == "cancelled"
    asyncio.run(check())


def test_repeated_reasoning_flags_without_disclosing_or_terminating():
    async def check():
        async with client(*(event({"reasoning_content": "private " * 128}) for _ in range(12)),
                          TEXT) as (model, sent, attempts, stream, activity):
            assert (await model.complete([], []))["content"] == "done"
            assert activity[-1]["repetitive"] is True
            assert safe_attempt(attempts[0])["repetitive"] is True
            assert "private" not in str(activity + attempts)
    asyncio.run(check())


def test_disconnected_streams_trigger_backpressure_but_truncation_does_not():
    from collaboration_runtime.backpressure import ProviderPressure
    pressure = ProviderPressure()
    for reason in ("length", "length", "disconnected"):
        pressure.observe({"outcome": "stream_error", "stream_failure": reason})
    assert pressure.capacity(4) == 4
    pressure.observe({"outcome": "stream_error", "stream_failure": "unexpected_eof"})
    assert pressure.capacity(4) == 2


def test_mixed_fields_mark_all_timings_and_terminal_usage_even_when_truncated():
    async def check():
        delta = {"content": "first", "reasoning_content": "xyz" * 2000,
                 "tool_calls": [call(0, "{}", name="read", id="a")]}
        async with client(event(delta, end="tool_calls"), DONE) as (model, _, attempts, _, activity):
            await model.complete([], [])
            record = safe_attempt(attempts[0])
            assert record["first_answer_ms"] == record["first_reasoning_ms"] == record["first_tool_ms"]
            assert record["first_output_ms"] <= record["last_output_ms"] <= record["done_ms"]
            assert record["repetitive"] and activity[-1]["phase"] == "tool"
        async with client(event(delta, end="length"), event(usage={"total_tokens": 77}), DONE) as (
                model, _, attempts, _, activity):
            with pytest.raises(ModelUnavailable):
                await model.complete([], [])
            record = safe_attempt(attempts[0])
            assert record["usage"]["total_tokens"] == 77
            assert record["stream_failure"] == "length"
    asyncio.run(check())


def test_json_proxy_cannot_authorize_malformed_tool_arguments():
    async def check():
        message = {"role": "assistant", "content": None, "tool_calls": [call(0, '{"file":', name="read", id="x")]}
        response = httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "tool_calls"}]})
        async with client(response=response) as (model, sent, attempts, *_):
            with pytest.raises(ModelUnavailable):
                await model.complete([], [])
            assert len(sent) == 1 and attempts[0]["status"] == "stream_error"
    asyncio.run(check())


@pytest.mark.parametrize("kind", ["heartbeat", "repeat", "deadline"])
def test_buffered_chunks_also_respect_deadlines(monkeypatch, kind):
    async def check():
        loop = asyncio.get_running_loop()
        now = loop.time()
        async def gap():
            nonlocal now
            now += 91
        chunks = [gap, b": heartbeat\n\n", gap, b": heartbeat\n\n"]
        if kind == "repeat":
            chunks = [event({"tool_calls": [call(0, "{", name="read", id="a")]}), gap,
                      event({"tool_calls": [call(0, "", name="read", id="a")]}), gap,
                      event({"tool_calls": [call(0, "}")]}, end="tool_calls"), DONE]
        if kind == "deadline":
            chunks = [gap, event({"content": "more"}), gap, TEXT]
        async with client(*chunks, decision_timeout=150 if kind == "deadline" else None) as (
                model, sent, attempts, stream, _):
            with monkeypatch.context() as mp:
                mp.setattr(loop, "time", lambda: now)
                with pytest.raises(ModelUnavailable, match="timed out"):
                    await model.complete([], [])
            assert stream.closed and len(sent) == 1
            assert attempts[0]["status"] == ("decision_timeout" if kind == "deadline" else "timeout")
    asyncio.run(check())


@pytest.mark.parametrize("arguments", ['{"path":"a","path":"b"}', '{"x":NaN}', '{"x":Infinity}', '{"x":1e600}',
                                       '{"file":"\\ud800"}'])
def test_nonstandard_or_ambiguous_json_must_not_enter_a_tool_decision(arguments):
    async def check():
        raw = event({"tool_calls": [call(0, arguments, name="record", id="act")]}, end="tool_calls")
        async with client(raw, DONE) as (model, requests, attempts, stream, _):
            with pytest.raises(ModelUnavailable):
                await model.complete([], [])
            assert stream.closed and len(requests) == 1
            assert safe_attempt(attempts[0])["stream_failure"] == "invalid_response"
    asyncio.run(check())


@pytest.mark.parametrize("broken", [b'data: {"choices": [', b'data: {"x":"\xff"}\r\n\r\n'])
def test_bad_utf8_or_unfinished_json_never_turns_into_an_effect(broken):
    async def check():
        async with client(broken, DONE) as (model, requests, attempts, stream, _):
            with pytest.raises(ModelUnavailable):
                await model.complete([], [])
            assert stream.closed and len(requests) == 1 and attempts[0]["status"] == "stream_error"
    asyncio.run(check())


def test_bounds_each_event_and_accumulated_output(monkeypatch):
    async def check():
        for name, limit, chunks in (
                ("MAX_EVENT_BYTES", 128, (b"data:" + b"x" * 120, b"x" * 10, DONE)),
                ("MAX_OUTPUT_BYTES", 30, (event({"content": "a" * 20}), event({"content": "界" * 5}), TEXT))):
            with monkeypatch.context() as mp:
                mp.setattr("collaboration_runtime.streaming." + name, limit)
                async with client(*chunks) as (model, requests, attempts, stream, _):
                    with pytest.raises(ModelUnavailable):
                        await model.complete([], [])
                    assert stream.closed and len(requests) == 1 and attempts[0]["status"] == "stream_error"
    asyncio.run(check())


@pytest.mark.parametrize("finish", ["absent", None, "", "stop", "length"])
def test_proxy_cannot_infer_completion_for_tool_calls(finish):
    async def check():
        message = {"role": "assistant", "content": None, "tool_calls": [call(0, "{}", name="write", id="x")]}
        choice = {"message": message}
        if finish != "absent":
            choice["finish_reason"] = finish
        response = httpx.Response(200, json={"choices": [choice]})
        async with client(response=response) as (model, sent, attempts, *_):
            with pytest.raises(ModelUnavailable):
                await model.complete([], [])
            assert len(sent) == 1
            assert attempts[0]["stream_failure"] == ("length" if finish == "length" else "invalid_response")
    asyncio.run(check())


@pytest.mark.parametrize("bad", ["wrong_type", "no_type", "not_an_object", "wrong_index"])
def test_proxy_rejects_malformed_nonstream_tool_metadata(bad):
    async def check():
        item = call(0, "{}", name="read", id="one")
        if bad == "wrong_type":
            item["type"] = "custom"
        elif bad == "no_type":
            del item["type"]
        elif bad == "not_an_object":
            item = list(item.items())
        else:
            item["index"] = 2
        msg = {"role": "assistant", "tool_calls": [item]}
        response = httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": "tool_calls"}]})
        async with client(response=response) as (model, sent, attempts, *_):
            with pytest.raises(ModelUnavailable):
                await model.complete([], [])
            assert len(sent) == 1 and attempts[0]["stream_failure"] == "invalid_response"
    asyncio.run(check())


def test_proxy_returns_an_explicit_complete_batch_once():
    async def check():
        item = call(0, '{"file":"a"}', name="read", id="one")
        del item["index"]
        msg = {"role": "assistant", "content": None, "tool_calls": [item]}
        response = httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": "tool_calls"}]})
        async with client(response=response) as (model, sent, attempts, *_):
            assert await model.complete([], []) == msg
            assert len(sent) == 1 and attempts[0]["status"] == "success"
    asyncio.run(check())
