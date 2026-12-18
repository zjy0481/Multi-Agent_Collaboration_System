"""Backpressure and deadline allocation use actual attempt and goal facts."""

import asyncio
from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import CourseModel, ModelUnavailable, model_request_context
from test_collaboration import OPERATOR
from test_delivery_priority import scheduler
from test_evaluation_reports import report
from test_harness_recovery import build, service, run_until_idle
from test_scheduler import Sandbox, current_delivery


def test_profile_respects_goal_budget_and_yields_long_provider_wait():
    async def run():
        async def handler(request):
            requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "23"})

        records, requests = [], []
        model = CourseModel("https://example.invalid", "model", "key")
        await model._client.aclose()
        model._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        token = model_request_context.set({"profile": "work", "decision_budget": 18,
                                           "record_attempt": records.append})
        try:
            with pytest.raises(ModelUnavailable):
                await model.complete([], [])
            assert len(requests) == 1
            assert requests[0].extensions["timeout"]["read"] <= 18
            assert records[0]["decision_timeout_ms"] == 18000
            assert records[0]["retry_after_seconds"] == 23
        finally:
            model_request_context.reset(token)
            await model.aclose()
    asyncio.run(run())


def test_runtime_reserves_goal_time_and_backs_off_after_rate_limit(tmp_path):
    class Inspect:
        seen = []

        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] == "task.assigned":
                ctx = model_request_context.get()
                self.seen.append(ctx.get("decision_budget"))
                ctx["record_attempt"]({"attempt": 1, "status": "http_error", "http_status": 429,
                                       "retry_after_seconds": 13, "usage": "malformed"})
                raise ModelUnavailable("rate limited")
            return {"role": "assistant", "content": "Recorded"}

    model = Inspect()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, task, _ = build(client)
        queue = scheduler(client)
        def deadline():
            with queue.db:
                queue.db.execute("INSERT INTO goal_deadlines VALUES (?,?,?,?)",
                                 (goal, (datetime.now(timezone.utc)+timedelta(seconds=100)).isoformat(),
                                  "host_policy", 100))
        client.portal.call(deadline)
        run_until_idle(client, queue)
        budget, = model.seen
        assert budget and 65 < budget <= 85
        scheduled = client.portal.call(lambda: queue.db.execute(
            "SELECT next_at-updated_at FROM work_recovery WHERE session_id=? AND state='retrying'",
            (owner["session_id"],)).fetchone())
        assert scheduled and 11 < scheduled[0] <= 14
        pressure = queue.runtime.pressure
        assert pressure.capacity(4) == 0
        assert pressure.capacity(4, now=pressure.resume_at+1) == 2
        assert pressure.capacity(4, now=pressure.resume_at+70) == 4
        attempt, = report(client, goal, OPERATOR)["latency"]["attempts"]
        assert attempt["seconds"] is None and attempt["http_status"] == 429 and attempt["usage"] == {}
        assert "malformed" not in json.dumps(attempt)
