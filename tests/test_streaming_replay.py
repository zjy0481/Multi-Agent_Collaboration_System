"""Reproduce No.4 using an offline streaming gateway and the four-role delivery pipeline."""
import json

import httpx
import pytest

import test_harness_replay as replay
from test_context_management import http_model
from test_harness_pipeline import Pipeline
from test_scheduler import current_delivery, tool
from test_streaming_model import DONE, event
from test_streaming_runtime import response


@pytest.mark.parametrize("trace, handoffs", [("STSTTSTT", []), ("STSTTSTW", [])])
def test_no4_mixed_failures_keep_work_moving_without_replaying_writes(tmp_path, monkeypatch, trace, handoffs):
    tried, coordinated = [], []

    class Incident(replay.Incident):
        def __init__(self, planned):
            super().__init__(planned)
            self.gateway = http_model(self.respond_http)

        async def complete(self, messages, tools):
            return await self.gateway.complete(messages, tools)

        async def aclose(self):
            await self.gateway.aclose()

        async def respond_http(self, request):
            body = json.loads(request.content)
            messages, tools = body["messages"], body.get("tools", [])
            answer = None
            if tools:
                payload = current_delivery(messages)
                purpose = payload["delivery"]["purpose"]
                if purpose == "task.replan":
                    coordinated.append(len(tried))
                    answer = tool("resume_work", "focus", {
                        "completed": "Only inspected the current work.", "next_step": "Create lines.txt.",
                        "expected_result": "One two-line file.", "verification": "Check its line count.",
                        "deferred": "Publication and submission.",
                    })
                elif (purpose in ("task.assigned", "task.ready")
                      and payload["task"]["terms"]["deliverables"][0] == self.files[0]):
                    assert body.get("stream") and body["reasoning_effort"] == "max"
                    if len(tried) < len(trace):
                        action = trace[len(tried)]
                        tried.append(action)
                        if action == "T":
                            return response(event({"reasoning_content": "partial-private"}), httpx.ReadTimeout("idle"))
                        if action == "S":
                            answer = tool("get_current_work", f"look-{len(tried)}", {})
                        else:
                            answer = tool("create_file", "create", {"path": self.files[0], "content": self.contents[0]})
                    else:
                        answer = await Pipeline.complete(self, messages, tools)
            if answer is None:
                answer = await super().complete(messages, tools)
            if not body.get("stream"):
                return httpx.Response(200, json={"choices": [{"message": answer}]})
            delta = dict(answer)
            if calls := delta.get("tool_calls"):
                delta["tool_calls"] = [dict(c, index=i) for i, c in enumerate(calls)]
            return response(event({"reasoning_content": "progress"}),
                            event(delta, end="tool_calls" if calls else "stop"), DONE)

    monkeypatch.setattr(replay, "Incident", Incident)
    sample = replay.replay(tmp_path, planned=True)
    assert "".join(tried) == trace and coordinated == handoffs
    assert sample["goal"] == "completed" and sample["counts"]["accepted_tasks"] == 3
    assert sample["actions"]["create_file"] == 3 and sample["actions"]["close_goal"] == 1
    assert not sample["errors"] and not sample["questions"]
    assert sample["metrics"]["interrupted_streams"] == trace.count("T")
    assert sample["metrics"]["recovery_attempts"] == trace.count("T")
