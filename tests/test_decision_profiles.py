import asyncio
import json

import httpx
import pytest

from collaboration_runtime.model import CourseModel, OpenCodeModel, ModelUnavailable, model_request_context
from collaboration_runtime.telemetry import request_profile


def run(profile, responses, *, cls=CourseModel, **options):
    async def check():
        requests, records = [], []
        async def handler(request):
            requests.append(request)
            result = responses[len(requests) - 1]
            if isinstance(result, Exception):
                raise result
            return httpx.Response(result, json={'choices': [{'message': {'role': 'assistant', 'content': 'private'}}], 'usage': {'total_tokens': 7, 'secret': 'private'}})
        model = cls('https://example.invalid', 'deepseek-v4.1-flash', 'secret-key', **options)
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        token = model_request_context.set({'profile': profile, 'record_attempt': records.append})
        try:
            try:
                result = await model.complete([{'role': 'user', 'content': 'private'}], [])
            except ModelUnavailable:
                result = None
            return result, requests, records
        finally:
            model_request_context.reset(token)
            await model.aclose()
    return asyncio.run(check())


@pytest.mark.parametrize('profile,read,budget', [('coordination', 45, 90), ('work', 180, 240)])
def test_profile_budgets_and_safe_record(profile, read, budget):
    result, requests, records = run(profile, [200])
    assert result['content'] == 'private'
    assert requests[0].extensions['timeout']['read'] == read
    assert records[0]['decision_timeout_ms'] == budget * 1000
    assert records[0]['usage'] == {'total_tokens': 7}
    assert records[0]['attempt'] == 1 and records[0]['status'] == 'success'
    assert 'private' not in repr(records) and 'secret-key' not in repr(records)
    assert 'timestamp' in records[0]


def test_coordination_uses_low_load_only_for_special_opencode_model():
    _, requests, _ = run('coordination', [200], cls=OpenCodeModel)
    payload = json.loads(requests[0].content)
    assert payload['thinking'] == {'type': 'disabled'}
    assert 'reasoning_effort' not in payload


def test_long_read_timeout_is_not_replayed():
    result, requests, records = run('work', [httpx.ReadTimeout('private'), 200])
    assert result is None and len(requests) == 1
    assert records[0]['status'] == 'timeout'


def test_explicit_timeouts_override_profile():
    _, requests, records = run('coordination', [200], timeout=12, decision_timeout=3)
    assert requests[0].extensions['timeout']['read'] == 12
    assert records[0]['decision_timeout_ms'] == 3000


def test_transient_error_retries_and_records_attempts(monkeypatch):
    async def no_delay(_):
        pass
    monkeypatch.setattr('collaboration_runtime.model.asyncio.sleep', no_delay)
    result, requests, records = run('coordination', [503, 200])
    assert result['content'] == 'private' and len(requests) == 2
    assert [(r['attempt'], r['status'], r['http_status']) for r in records] == [(1, 'http_error', 503), (2, 'success', 200)]


def test_record_failure_does_not_change_result():
    async def check():
        model = CourseModel('https://example.invalid', 'model', 'key')
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]})))
        def broken(record):
            raise RuntimeError('sensitive')
        token = model_request_context.set({'profile': 'coordination', 'record_attempt': broken})
        try:
            assert (await model.complete([], []))['content'] == 'ok'
        finally:
            model_request_context.reset(token)
            await model.aclose()
    asyncio.run(check())


def test_small_decision_deadline_stops_pending_request():
    async def check():
        async def handler(request):
            await asyncio.sleep(1)
            return httpx.Response(200)
        model = CourseModel('https://example.invalid', 'model', 'key', decision_timeout=0.01)
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        records = []
        token = model_request_context.set({'profile': 'work', 'record_attempt': records.append})
        try:
            with pytest.raises(ModelUnavailable):
                await model.complete([], [])
            assert records[0]['status'] == 'decision_timeout'
        finally:
            model_request_context.reset(token)
            await model.aclose()
    asyncio.run(check())


@pytest.mark.parametrize(("purpose", "context", "expected"), [
    ("goal.close_ready", {}, "coordination"),
    ("goal.terminal", {}, "coordination"),
    ("task.replan", {}, "work"),
    ("clarification.resume", {"work_purpose": "task.replan"}, "work"),
    ("clarification.resume", {"source_message": {"kind": "assignment"}}, "work"),
    ("clarification.resume", {"source_message": {"kind": "chat"}}, "coordination"),
    ("task.needs_recheck", {"recheck": {"action": "revise_task"}}, "work"),
    ("task.needs_recheck", {"recheck": {"action": "return_submission"}}, "work"),
    ("task.needs_recheck", {"recheck": {"action": "replace_result"}}, "work"),
    ("goal.active", {"message": {"kind": "assignment"}}, "work"),
    ("git.result", {"work_purpose": "task.assigned"}, "work"),
    ("message", {"message": {"kind": "chat"}}, None),
])
def test_repaired_deliveries_keep_the_profile_of_their_stage(purpose, context, expected):
    assert request_profile({"delivery": {"purpose": purpose}, **context}) == expected


def test_validation_timings_separate_probes_from_tests_and_ignore_unknown_modes():
    from collaboration_runtime.telemetry import command_timing
    for mode in ("probe", "test"):
        assert command_timing("run_validation", {"passed": True, "mode": mode})["validation_mode"] == mode
    assert "validation_mode" not in command_timing("verify_package", {"passed": True, "mode": "sensitive"})
    assert "validation_mode" not in command_timing("run_command", {"exit_code": 0, "mode": "test"})


def test_attempt_exposes_non_streaming_wait_and_response_handling_without_secrets():
    from collaboration_runtime.telemetry import safe_attempt
    _, _, records = run('work', [200])
    attempt = safe_attempt(records[0])
    assert attempt['request_wait_ms'] >= 0
    assert attempt['response_handling_ms'] >= 0
    assert 'generation_ms' not in attempt
    assert 'private' not in repr(attempt) and 'secret-key' not in repr(attempt)


def test_timeout_records_wait_but_no_response_handling():
    from collaboration_runtime.telemetry import safe_attempt
    _, _, records = run('work', [httpx.ReadTimeout('private')])
    attempt = safe_attempt(records[0])
    assert attempt['request_wait_ms'] >= 0
    assert 'response_handling_ms' not in attempt


def test_direct_deepseek_work_keeps_max_thinking():
    from collaboration_runtime.model import ChatCompletionsModel
    class Direct(ChatCompletionsModel):
        def __init__(self, base, model, key, **options):
            super().__init__(base, model, key, mode="deepseek", **options)
    _, requests, _ = run('work', [200], cls=Direct)
    payload = json.loads(requests[0].content)
    assert payload['thinking'] == {'type': 'enabled'}
    assert payload['reasoning_effort'] == 'max'


def test_other_opencode_deepseek_work_uses_max_without_changing_unprofiled_default():
    class OtherOpenCode(OpenCodeModel):
        def __init__(self, base, model, key, **options):
            super().__init__(base, 'deepseek-other', key, **options)
    _, requests, _ = run('work', [200], cls=OtherOpenCode)
    payload = json.loads(requests[0].content)
    assert payload['thinking'] == {'type': 'enabled'}
    assert payload['reasoning_effort'] == 'max'
