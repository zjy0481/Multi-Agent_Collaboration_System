"""Offline reproductions of large model decisions on the real delivery loop."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from collaboration_runtime import runtime
from collaboration_runtime.model import OpenCodeModel, model_request_context
from test_collaboration import OPERATOR, send
from test_delegation import context, key
from test_harness_recovery import build, service, run_until_idle
from test_delivery_priority import run_one, scheduler
from test_progress_budget import event_data
from test_scheduler import current_delivery, tool
from test_task_results import submission
from test_work_handoffs import rows
from test_workspace import MemorySandbox


class LargeDecision:
    identity = {"mode": "opencode", "model": "deepseek-v4.1-flash"}

    def __init__(self):
        self.requests = []

    async def complete(self, messages, tools):
        if current_delivery(messages)["delivery"]["purpose"] != "task.assigned":
            return {"role": "assistant", "content": "Noted"}
        self.requests.append(messages)
        step = len(self.requests)
        if step <= 3:
            model_request_context.get()["record_attempt"]({
                "status": "success", "http_status": 200, "attempt": 1,
                "usage": {"prompt_tokens": (16253, 30125, 30116)[step - 1]},
            })
        if step < 3:
            return {**tool("run_command", f"probe-{step}", {"command": f"check-{step}"}),
                    "reasoning_content": "p" * 49000}
        if step == 3:
            calls = [tool("create_file", f"write-{i}", {"path": f"src/{i}.py", "content": "f" * length})
                     ["tool_calls"][0] for i, length in enumerate((244, 1696, 10250, 825, 6701))]
            return {"role": "assistant", "content": None, "tool_calls": calls,
                    "reasoning_content": "r" * 85506}
        return tool("submit_result", "deliver", {**submission(self.version), "task_id": self.task})


def setup_work(client, sandbox, model):
    _, _, owner, _, _, _, model.task, model.version = build(client)
    actor = client.portal.call(client.app.state.workspace.actor, owner["session_id"])
    sandbox.prepare(actor.workspace_id)
    return scheduler(client)


def test_five_writes_survive_large_reasoning_before_fourth_decision(tmp_path, monkeypatch):
    constraint = "Do not replace existing files. " + "acceptance requirement " * 300
    monkeypatch.setattr(runtime, "DELIVERY_PROMPT", runtime.DELIVERY_PROMPT + constraint)
    model, sandbox = LargeDecision(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = setup_work(client, sandbox, model)
        run_until_idle(client, queue)
        writes = rows(client, queue, "SELECT state,result FROM execution_receipts WHERE name='create_file'")
        assert len(writes) == 5 and all(w["state"] == "completed" and json.loads(w["result"])["ok"] for w in writes)
        assert len(model.requests) == 4
        fourth = model.requests[3]
        assert constraint in fourth[0]["content"]
        assert fourth[-6]["reasoning_content"] == "r" * 85506
        assert [m["tool_call_id"] for m in fourth[-5:]] == [f"write-{i}" for i in range(5)]
        assert len(json.loads(fourth[-6]["tool_calls"][2]["function"]["arguments"])["content"]) == 10250
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1
        assert not event_data(client, queue, "model.failed")
        inputs = event_data(client, queue, "model.input")
        assert inputs[-1]["context_window_tokens"] == 1_000_000
        assert 0 < inputs[-1]["tool_tokens"] < inputs[-1]["estimated_input_tokens"] < inputs[-1]["input_limit_tokens"]
        assert inputs[-1]["calibrated"] and not inputs[0]["calibrated"]
        assert "r" * 40 not in str(inputs)


def test_runtime_honors_configured_model_window(tmp_path, monkeypatch):
    monkeypatch.setattr("collaboration_runtime.model.PROJECT_ENV", tmp_path / ".env")
    (tmp_path / "llm.toml").write_text(
        "[runtime]\ncontext_window_tokens=131072\noutput_reserve_tokens=32768\n", encoding="utf-8")
    model, sandbox = LargeDecision(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = setup_work(client, sandbox, model)
        run_until_idle(client, queue)
        inputs = event_data(client, queue, "model.input")
        assert len(inputs) == 4
        assert all(i["context_window_tokens"] == 131072 and i["output_reserve_tokens"] == 32768
                   and i["estimated_input_tokens"] <= i["input_limit_tokens"] < 131072 - 32768 for i in inputs)


@pytest.mark.parametrize("setting", [
    "context_window_tokens=true", "context_window_tokens=0", "output_reserve_tokens=2.5",
    "context_window_tokens=8192\noutput_reserve_tokens=8192",
])
def test_invalid_model_window_fails_at_startup(tmp_path, monkeypatch, setting):
    monkeypatch.setattr("collaboration_runtime.model.PROJECT_ENV", tmp_path / ".env")
    (tmp_path / "llm.toml").write_text("[runtime]\n" + setting, encoding="utf-8")
    with pytest.raises(ValueError, match="context_window_tokens|output_reserve_tokens"):
        with TestClient(service(tmp_path, LargeDecision(), MemorySandbox())):
            pytest.fail("invalid window accepted")


def configure_small_window(tmp_path, monkeypatch):
    monkeypatch.setattr("collaboration_runtime.model.PROJECT_ENV", tmp_path / ".env")
    (tmp_path / "llm.toml").write_text(
        "[runtime]\ncontext_window_tokens=49152\noutput_reserve_tokens=12288\n", encoding="utf-8")


def test_single_oversize_decision_rebuilds_from_committed_receipts(tmp_path, monkeypatch):
    configure_small_window(tmp_path, monkeypatch)
    model, sandbox = LargeDecision(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = setup_work(client, sandbox, model)
        run_until_idle(client, queue)
        assert len(model.requests) == 4
        last = model.requests[-1]
        assert current_delivery(last)["task"]["id"] == model.task
        assert "r" * 100 not in str(last) and "f" * 100 not in str(last)
        archives = [group for m in last if m["role"] == "user" and "archived_tool_exchanges" in m["content"]
                    for group in json.loads(m["content"])["archived_tool_exchanges"]]
        writes, = [g for g in archives if len(g["calls"]) == 5]
        assert [c["id"] for c in writes["calls"]] == [f"write-{i}" for i in range(5)]
        assert [r["evidence"]["path"] for r in writes["receipts"]] == [f"src/{i}.py" for i in range(5)]
        assert all(r["ok"] for r in writes["receipts"])
        assert all(f"probe-{i}" in str(last) for i in (1, 2))
        assert all(i["estimated_input_tokens"] <= i["input_limit_tokens"]
                   for i in event_data(client, queue, "model.input"))
        checkpoint, = rows(client, queue, """SELECT history FROM execution_checkpoints JOIN scheduled_turns
                                            USING(turn_id) WHERE purpose='task.assigned'""")
        assert "r" * 85506 in checkpoint["history"] and "f" * 10250 in checkpoint["history"]
        assert len(rows(client, queue, "SELECT * FROM execution_receipts WHERE name='create_file'")) == 5
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1
        assert event_data(client, queue, "model.context_compacted")[-1]["strategy"] == "checkpoint"


def test_tool_pruning_preserves_head_tail_and_status_before_summary(tmp_path):
    class Logs(MemorySandbox):
        def run(self, workspace_id, command, **kwargs):
            return {"stdout": "start" + "a" * 120_000 + "final line", "stderr": "assertion failed",
                    "timed_out": False, "exit_code": 1}

    class Work:
        def __init__(self):
            self.inputs = []

        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] != "task.assigned":
                return {"role": "assistant", "content": "Noted"}
            self.inputs.append(messages)
            if len(self.inputs) == 1:
                return {**tool("run_command", "check", {"command": "verify"}), "reasoning_content": "keep"}
            return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})

    model, sandbox = Work(), Logs()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = setup_work(client, sandbox, model)
        run_until_idle(client, queue)
        _, after = model.inputs
        assert after[-2]["reasoning_content"] == "keep" and after[-1]["tool_call_id"] == "check"
        result = json.loads(after[-1]["content"])["result"]
        assert result["stdout"].startswith("start") and result["stdout"].endswith("final line")
        assert len(result["stdout"]) < 8192 and "pruned" in result["stdout"]
        assert result["exit_code"] == 1 and result["stderr"] == "assertion failed"
        assert event_data(client, queue, "model.context_compacted")[-1]["strategy"] == "prune"
        receipt, = rows(client, queue, "SELECT result FROM execution_receipts WHERE name='run_command'")
        assert "a" * 120_000 in receipt["result"]


@pytest.mark.parametrize("outcome", ["summary", "failed", "tool", "oversized"])
def test_summary_is_bounded_untrusted_and_never_runs_tools(tmp_path, outcome):
    normal, summaries = [], []
    previous = "Earlier decision " + "previous notes " * 2700
    note = "Remember the locked version v1."

    def respond(request):
        body = json.loads(request.content)
        if not body.get("tools"):
            summaries.append(body)
            if outcome == "failed":
                return httpx.Response(500, text="private diagnostics")
            reply = {"role": "assistant", "content": note, "reasoning_content": "summary-private"}
            if outcome == "tool":
                reply.update(tool("run_command", "untrusted", {"command": "do not run"}), content=note)
            if outcome == "oversized":
                reply["content"] = note + "oversized " * 5000
        else:
            normal.append(body["messages"])
            if len(normal) == 1:
                reply = {"role": "assistant", "content": previous, "reasoning_content": "raw-thought"}
            elif len(normal) == 2:
                reply = tool("list_participants", "roster", {})
            else:
                reply = {"role": "assistant", "content": "Done"}
        end = "tool_calls" if reply.get("tool_calls") else "stop"
        return httpx.Response(200, json={"choices": [{"message": reply, "finish_reason": end}]})

    model = http_model(respond)
    with TestClient(service(tmp_path, model, MemorySandbox())) as client:
        base, lead, _, _, goal = context(client)
        queue = scheduler(client)
        queue.runtime.context_chars = 32_000
        client.portal.call(run_one, queue)
        send(client, base, OPERATOR, request_id=key(), text="latest constraint", goal_id=goal,
             mentions=[lead["member_id"]])
        client.portal.call(run_one, queue)
        assert len(normal) == 3
        aux, = summaries
        assert aux["thinking"] == {"type": "disabled"} and 0 < aux["max_tokens"] <= 2048
        assert "Earlier decision" in str(aux) and "raw-thought" not in str(aux)
        assert "latest constraint" not in str(aux)
        for items in normal[1:]:
            assert current_delivery(items)["message"]["text"] == "latest constraint"
            assert (note in str(items)) is (outcome == "summary")
            assert previous not in str(items) and "summary-private" not in str(items)
            assert "private diagnostics" not in str(items)
        assert len(rows(client, queue, "SELECT * FROM execution_receipts WHERE name='list_participants'")) == 1
        assert not rows(client, queue, "SELECT * FROM execution_receipts WHERE name='run_command'")
        events = rows(client, queue, """SELECT payload FROM events WHERE type LIKE 'model.%'""")
        assert note not in str(events) and "private diagnostics" not in str(events)
        inputs = [json.loads(r["payload"]) for r in rows(client, queue,
                  "SELECT payload FROM events WHERE type='model.input'")]
        assert len(inputs) == len(normal) + len(summaries)
        auxiliary, = [item for item in inputs if item.get("profile") == "compaction"]
        assert auxiliary["tools"] == auxiliary["tool_tokens"] == 0 and auxiliary["estimated_input_tokens"] > 0
        from test_evaluation_reports import report

        latency = report(client, goal, OPERATOR)["latency"]
        assert latency["harness"]["model_decisions"] == len(latency["model_decisions"]) == 3
        assert latency["harness"]["summary_requests"] == len(latency["summary_requests"]) == 1
        assert latency["harness"]["model_input_observations"] == 4
        assert len([i for i in latency["model_inputs"] if i.get("profile") == "compaction"]) == 1
        assert len(latency["attempts"]) == 4


def http_model(respond):
    model = OpenCodeModel("https://example.invalid", "deepseek-v4.1-flash", "offline-key")
    asyncio.run(model._client.aclose())
    model._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    return model


@pytest.mark.parametrize("failure", ["code", "message", "twice", "unrelated"])
def test_confirmed_overflow_retries_only_smaller_decision_then_hands_off(tmp_path, failure):
    requests, replans = [], []

    def respond(request):
        body = json.loads(request.content)
        delivery = current_delivery(body["messages"])
        purpose = delivery["delivery"]["purpose"]
        reply = {"role": "assistant", "content": "Noted"}
        if purpose == "task.assigned":
            requests.append(body)
            if len(requests) == 1:
                reply = {**tool("run_command", "once", {"command": "verify"}),
                         "reasoning_content": "r" * 30_000}
            elif len(requests) == 2 or failure == "twice" and len(requests) == 3:
                if failure == "message":
                    error = {"message": "This model's maximum context length is 32768 tokens. "
                                        "However, you requested 41000 tokens. private data"}
                elif failure == "unrelated":
                    error = {"code": "invalid_request_error", "message": "invalid tools: private data"}
                else:
                    error = {"code": "context_length_exceeded", "message": "private data"}
                return httpx.Response(400, json={"error": error})
            else:
                reply = tool("submit_result", "deliver", {**submission(model.version), "task_id": model.task})
        if purpose == "task.replan":
            replans.append(delivery["blocker"])
            reply = tool("resume_work", "focus", {"next_step": "Use the recorded check and submit."})
        end = "tool_calls" if reply.get("tool_calls") else "stop"
        return httpx.Response(200, json={"choices": [{"message": reply, "finish_reason": end}]})

    model, sandbox = http_model(respond), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = setup_work(client, sandbox, model)
        run_until_idle(client, queue)
        assert len(sandbox.runs) == 1
        assert "private data" not in str(rows(client, queue, "SELECT payload FROM events"))
        assert "private data" not in str(replans)
        if failure == "unrelated":
            assert len(requests) == 2 and not replans
            assert not event_data(client, queue, "model.context_overflow")
            return
        assert len(requests) == (4 if failure == "twice" else 3)
        assert len(json.dumps(requests[2])) < len(json.dumps(requests[1]))
        assert requests[1]["tools"] == requests[2]["tools"] and requests[2]["reasoning_effort"] == "max"
        assert all("once" in str(r["messages"]) and "r" * 100 not in str(r["messages"]) for r in requests[2:])
        if failure == "twice":
            assert replans == [{"stage": "owner", "cause": "context_overflow", "can_resume": True}]
            assert "Use the recorded check" in str(requests[3])
        else:
            assert not replans
        assert not event_data(client, queue, "model.retry_requested")
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1
        assert event_data(client, queue, "model.context_compacted")[0]["reason"] == "provider_overflow"


@pytest.mark.parametrize("change", ["larger", "expired"])
def test_unrecoverable_overflow_requests_configuration_help_only_after_lead(tmp_path, monkeypatch, change):
    from collaboration_runtime.model import ContextOverflow
    from test_environment_waits import activity, recheck
    from test_work_handoffs import sweep

    class Blocked:
        identity = {"mode": "course", "model": "class-model"}
        handoffs = 0
        attempts = 0
        ready = False

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "task.assigned":
                self.attempts += 1
                if self.attempts == 1:
                    return {**tool("run_command", "once", {"command": "verify"}), "reasoning_content": "r" * 15000}
                if not self.ready:
                    raise ContextOverflow("model context limit")
                assert "once" in str(messages) and "r" * 100 not in str(messages)
                return tool("submit_result", "delivery", {**submission(self.version), "task_id": self.task})
            if p["delivery"]["purpose"] == "task.replan":
                self.handoffs += 1
            return {"role": "assistant", "content": "No further actions"}

    model, sandbox = Blocked(), MemorySandbox()
    monkeypatch.setattr("collaboration_runtime.model.PROJECT_ENV", tmp_path / ".env")
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, _, owner, _, _, _, model.task, model.version = build(client)
        sandbox.prepare(client.portal.call(client.app.state.workspace.actor, owner["session_id"]).workspace_id)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.attempts == 3 and model.handoffs == 1
        assert not activity(client, base).get("environment_requests")
        sweep(client, queue, rounds=2)
        assert model.attempts == 3 and model.handoffs == 3
        wait, = activity(client, base)["environment_requests"]
        assert wait["dependency"] == "model_context" and "llm.toml" in wait["action"]
        assert "自动" in wait["condition"] and "r" * 100 not in str(wait)
        assert not rows(client, queue, "SELECT * FROM human_questions")
        recheck(client, queue)
        assert model.attempts == 3 and len(sandbox.runs) == 1

    if change == "larger":
        (tmp_path / "llm.toml").write_text("[runtime]\ncontext_window_tokens=131072\n", encoding="utf-8")
    model.ready = True
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        recheck(client, queue, expired=change == "expired")
        assert not activity(client, base).get("environment_requests")
        assert len(sandbox.runs) == 1
        assert model.attempts == (4 if change == "larger" else 3)
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == int(change == "larger")


def test_direct_session_applies_window_without_assuming_a_team_delivery(tmp_path):
    class Direct:
        def __init__(self):
            self.inputs = []

        async def complete(self, messages, tools):
            self.inputs.append(messages)
            if len(self.inputs) == 1:
                return {**tool("run_command", "check", {"command": "probe"}), "reasoning_content": "r" * 160000}
            return {"role": "assistant", "content": "Done"}

    from test_runtime import wait_for_terminal
    from test_scheduler import Sandbox

    model, sandbox = Direct(), Sandbox()
    with TestClient(service(tmp_path, model, sandbox), headers={"Authorization": "Bearer " + OPERATOR}) as client:
        result = client.post("/v1/sessions/developer/turns", json={"text": "Keep this precise requirement"})
        assert result.status_code == 202
        assert wait_for_terminal(client, "developer", result.json()["turn_id"])["status"] == "completed"
        assert len(model.inputs) == 2 and len(sandbox.commands) == 1
        assert "r" * 100 not in str(model.inputs[-1])
        assert "Keep this precise requirement" in str(model.inputs[-1])
        assert "check" in str(model.inputs[-1])


@pytest.mark.parametrize("expired", [False, True])
def test_replan_itself_can_wait_for_model_context_after_owner_timeout(tmp_path, monkeypatch, expired):
    from collaboration_runtime.model import ContextOverflow
    from test_environment_waits import activity, recheck
    from test_scheduler import Sandbox
    from test_work_handoffs import TimedOut, sweep

    class OverflowingLead(TimedOut):
        ready = False

        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] == "task.replan" and not self.ready:
                raise ContextOverflow("model context limit")
            return await super().complete(messages, tools)

    model, sandbox = OverflowingLead(), Sandbox()
    monkeypatch.setattr("collaboration_runtime.model.PROJECT_ENV", tmp_path / ".env")
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, _, _, _, _, _, model.task, model.version = build(client)
        queue = scheduler(client)
        sweep(client, queue)
        assert model.failures == 3
        wait, = activity(client, base)["environment_requests"]
        assert wait["dependency"] == "model_context"
        assert rows(client, queue, "SELECT outcome FROM work_handoffs") == [{"outcome": "pending"}]
        assert rows(client, queue, """SELECT s.purpose FROM environment_waits w
                    JOIN scheduled_turns s USING(turn_id) WHERE w.ended_at IS NULL""") == [{"purpose": "task.replan"}]

    if not expired:
        (tmp_path / "llm.toml").write_text("[runtime]\ncontext_window_tokens=131072\n", encoding="utf-8")
    model.ready = True
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        recheck(client, queue, expired=expired)
        assert not activity(client, base).get("environment_requests")
        assert rows(client, queue, "SELECT outcome FROM work_handoffs") == [
            {"outcome": "failed" if expired else "resumed"}]
        assert len(model.resumed) == len(model.handoffs) == int(not expired)
        assert len(rows(client, queue, "SELECT * FROM task_submissions")) == int(not expired)
        assert [cmd for _, cmd in sandbox.commands] == ["one check"]
        assert not rows(client, queue, "SELECT * FROM work_recovery WHERE reason='handoff'")


@pytest.mark.parametrize("handoff", [False, True])
def test_repeated_archived_writes_are_declined_and_changed_workspace_can_be_retested(tmp_path, handoff):
    from collaboration_runtime.model import ContextOverflow

    class Files(MemorySandbox):
        def __init__(self):
            super().__init__()
            self.writes = []

        def write_bytes(self, workspace_id, path, content, *, mode):
            self.writes.append((mode, content))
            changed = self.files[workspace_id].get(path) != content
            super().write_bytes(workspace_id, path, content, mode=mode)
            return changed

    class Repeating:
        attempts = 0

        async def complete(self, messages, tools):
            purpose = current_delivery(messages)["delivery"]["purpose"]
            if purpose == "task.replan":
                return tool("resume_work", "resume", {"next_step": "Finish the remaining work."})
            if purpose != "task.assigned":
                return {"role": "assistant", "content": "Noted"}
            self.attempts += 1
            attempt = self.attempts
            if attempt == 2 or handoff and attempt == 3:
                raise ContextOverflow("model context length exceeded")
            retry = 3 + int(handoff)
            # Exercise replay protection for both batched and separate decisions.
            last_retry = retry + (2 if handoff else 0)
            if attempt == 1 or retry <= attempt <= last_retry:
                calls = [tool("create_file", f"create-{attempt}", {"path": "a.py", "content": "draft"}),
                         tool("update_file", f"update-{attempt}", {"path": "a.py", "content": "checked"}),
                         tool("run_command", f"run-{attempt}", {"command": "verify"})]
                if attempt >= retry:
                    assert "archived_tool_exchanges" in str(messages)
                    calls[-1]["tool_calls"][0]["function"]["arguments"] = '{"artifact_version_ids":[],"command":"verify"}'
                    if handoff:
                        return calls[attempt - retry]
                return {"role": "assistant", "content": None, "reasoning_content": "r" * 25000,
                        "tool_calls": [c["tool_calls"][0] for c in calls]}
            if attempt == last_retry + 1:
                return tool("update_file", "edit", {"path": "a.py", "content": "new work"})
            if attempt == last_retry + 2:
                return tool("run_command", "retest", {"command": "verify"})
            return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})

    model, sandbox = Repeating(), Files()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = setup_work(client, sandbox, model)
        run_until_idle(client, queue)
        assert sandbox.writes == [("create", b"draft"), ("update", b"checked"), ("update", b"new work")]
        assert [command for _, command, _ in sandbox.runs] == ["verify", "verify"]
        skipped = event_data(client, queue, "tool.skipped")
        assert [e["name"] for e in skipped] == ["create_file", "update_file", "run_command"]
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1
        assert len(rows(client, queue, "SELECT * FROM work_handoffs")) == int(handoff)


def test_invalid_json_in_completed_rejection_cannot_block_the_next_decision(tmp_path):
    class Invalid:
        decisions = 0

        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] != "task.assigned":
                return {"role": "assistant", "content": "Noted"}
            self.decisions += 1
            if self.decisions == 1:
                call = tool("create_file", "invalid", {})
                call["tool_calls"][0]["function"]["arguments"] = "{" + "x" * 180000
                return call
            assert "invalid_arguments" in str(messages) and "Invalid tool arguments" in str(messages)
            assert "x" * 100 not in str(messages)
            return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})

    model, sandbox = Invalid(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = setup_work(client, sandbox, model)
        run_until_idle(client, queue)
        assert model.decisions == 2
        assert len(rows(client, queue, "SELECT * FROM execution_receipts WHERE name='create_file'")) == 1
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1
        assert not any(files for files in sandbox.files.values())


@pytest.mark.parametrize("edit", ["apply_patch", "update_file"])
@pytest.mark.parametrize("same_batch", [True, False])
def test_noop_edit_cannot_unlock_an_archived_command(tmp_path, edit, same_batch):
    from collaboration_runtime.model import ContextOverflow

    class Files(MemorySandbox):
        def write_bytes(self, workspace_id, path, content, *, mode):
            changed = self.files[workspace_id].get(path) != content
            super().write_bytes(workspace_id, path, content, mode=mode)
            return changed

        def apply_patch(self, workspace_id, path, *, old_text, new_text, **kwargs):
            assert self.files[workspace_id][path] == old_text.encode() == new_text.encode()
            return {"path": path, "changed": False}

    class NoChange:
        attempts = 0

        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] != "task.assigned":
                return {"role": "assistant", "content": "Noted"}
            self.attempts += 1
            run = tool("run_command", f"check-{self.attempts}", {"command": "side-effect"})
            if self.attempts == 1:
                first = tool("create_file", "create", {"path": "work", "content": "x"})
                first["tool_calls"].extend(run["tool_calls"])
                return {**first, "reasoning_content": "r" * 30000}
            if self.attempts == 2:
                raise ContextOverflow("input too long")
            if self.attempts == 3:
                args = {"content": "x"} if edit == "update_file" else {"new_text": "x", "old_text": "x"}
                attempt = tool(edit, "same", {"path": "work", **args})
                if same_batch:
                    attempt["tool_calls"].extend(run["tool_calls"])
                return attempt
            if self.attempts == 4 and not same_batch:
                return run
            return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})

    model, sandbox = NoChange(), Files()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = setup_work(client, sandbox, model)
        run_until_idle(client, queue)
        edited, = [e for e in event_data(client, queue, "tool.completed") if e["name"] == edit]
        assert edited["result"]["result"]["changed"] is False
        assert len(sandbox.runs) == 1
        skipped, = event_data(client, queue, "tool.skipped")
        assert skipped["name"] == "run_command"
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1


@pytest.mark.parametrize("next_direct", [False, True])
def test_mixed_member_history_uses_source_of_each_message_for_summaries(tmp_path, next_direct):
    from test_collaboration import auth, setup_team
    from test_runtime import wait_for_terminal

    user_json = json.dumps({"delivery": {"purpose": "notes"}, "constraint": "Keep the original records."})
    summaries = []

    class MixedHistory:
        supports_compaction = True

        async def complete(self, messages, tools):
            if model_request_context.get().get("profile") == "compaction":
                summaries.append(json.loads(messages[-1]["content"]))
                return {"role": "assistant", "content": "History note"}
            answer = "earlier decision " * 2500 if messages[-1]["content"] == user_json else "Noted"
            return {"role": "assistant", "content": answer}

    with TestClient(service(tmp_path, MixedHistory(), MemorySandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        queue = scheduler(client)
        session = lead["session_id"]
        client.headers.update(auth(tokens[lead["member_id"]]))

        def direct(text):
            response = client.post(f"/v1/sessions/{session}/turns", json={"text": text})
            assert response.status_code == 202
            assert wait_for_terminal(client, session, response.json()["turn_id"])["status"] == "completed"

        def group(text):
            send(client, base, OPERATOR, request_id=key(), text=text, mentions=[lead["member_id"]])
            client.portal.call(run_one, queue)

        group("Earlier group request")
        direct(user_json)
        queue.runtime.context_chars = 32_000
        (direct if next_direct else group)("Current request")
        transcript, = summaries
        history = [m["content"] for m in transcript if m["role"] == "user"]
        assert user_json in history
        prior, = [item for item in history if isinstance(item, dict)]
        assert prior["message"]["text"] == "Earlier group request"
        assert "delivery" not in prior and "Current request" not in str(transcript)
