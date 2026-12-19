"""Exercise full delivery, HTTP stream, journal, workspace, UI projection and report boundaries."""
import asyncio
import json
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from test_collaboration import OPERATOR, auth
from test_context_management import http_model
from test_delegation import ok
from test_delivery_priority import scheduler
from test_evaluation_reports import report
from test_goal_lifecycle import terminate
from test_harness_recovery import build, due, run_until_idle, service, workflow
from test_scheduler import current_delivery, wait_until
from test_streaming_model import DONE, TEXT, Stream, call, event
from test_task_results import submission
from test_work_handoffs import rows
from test_workspace import MemorySandbox


def response(*chunks):
    return httpx.Response(200, stream=Stream(chunks), headers={"Content-Type": "text/event-stream"})


def action(name, key, args):
    return event({"tool_calls": [call(0, json.dumps(args), name=name, id=key)]}, end="tool_calls") + DONE


def route(owner):
    def respond(request):
        body = json.loads(request.content)
        delivery = current_delivery(body["messages"])["delivery"]
        if delivery["purpose"] == "task.assigned":
            assert body["stream"]
            return owner(body)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "Noted"}}]})
    return http_model(respond)


def prepare(client, sandbox):
    base, lead, owner, reviewer, tokens, goal, task, version = build(client)
    actor = client.portal.call(client.app.state.workspace.actor, owner["session_id"])
    sandbox.prepare(actor.workspace_id)
    return base, goal, task, version, scheduler(client)


async def run_to_owner(queue):
    for _ in range(24):
        job = queue._claim_one()
        assert job is not None
        queue.runtime.launch(*job)
        purpose = queue.db.execute("SELECT purpose FROM scheduled_turns WHERE turn_id=?", (job[1],)).fetchone()[0]
        if purpose == "task.assigned":
            return job[1]
        await queue.runtime.active[job[0]].task
    pytest.fail("expected an owner turn")


@pytest.mark.parametrize("interrupt", ["cancel", "restart", "visibility"])
def test_partial_call_never_runs_or_leaks_even_on_stop(tmp_path, interrupt):
    entered, closed = Event(), Event()
    attempts = []
    sandbox = MemorySandbox()

    async def waiting():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    def owner(body):
        attempts.append(body)
        if len(attempts) == 1:
            return response(event({"reasoning_content": "sensitive-thought"}),
                            event({"tool_calls": [call(0, '{"command":"partial-private', id="x", name="run_command")]}),
                            waiting, TEXT)
        assert "sensitive-thought" not in str(body) and "partial-private" not in str(body)
        return response(action("submit_result", "deliver", {**submission(version), "task_id": task}))

    with TestClient(service(tmp_path, route(owner), sandbox)) as client:
        base, goal, task, version, queue = prepare(client, sandbox)
        turn = client.portal.call(run_to_owner, queue)
        assert entered.wait(5)
        live, = workflow(client, base).values()
        delivery = ok(client.get(f"{base}/delivery-requests", headers=auth(OPERATOR)))["tasks"][0]["execution"]
        if interrupt == "visibility":
            for view in (live, delivery):
                signal = view["model_activity"]
                assert signal["phase"] == "tool" and signal["last_output_at"]
                assert signal["idle_timeout_seconds"] == 180
                assert "sensitive-thought" not in str(view) and "partial-private" not in str(view)
                assert "run_command" not in str(view) and turn not in str(view)
        if interrupt != "restart":
            ok(terminate(client, base, OPERATOR, goal, 1, "cancelled"))
            assert closed.wait(5)
            wait_until(lambda: not client.portal.call(lambda: bool(queue.runtime.active)), timeout=5)
            assert not any("model_activity" in w for w in workflow(client, base).values())
        assert not sandbox.runs
        assert not rows(client, queue, "SELECT * FROM execution_receipts WHERE turn_id=?", (turn,))
        saved = rows(client, queue, "SELECT history FROM execution_checkpoints WHERE turn_id=?", (turn,))
        assert "partial-private" not in str(saved) and "sensitive-thought" not in str(saved)
    assert closed.is_set()
    if interrupt == "restart":
        with TestClient(service(tmp_path, route(owner), sandbox)) as client:
            queue = scheduler(client)
            assert "model_activity" not in str(workflow(client, base))
            run_until_idle(client, queue)
            assert not sandbox.runs and len(attempts) == 2
            assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1


def test_stream_failure_restarts_only_the_model_and_reports_aggregate_times(tmp_path):
    sandbox = MemorySandbox()
    received = []

    def owner(body):
        received.append(body)
        if len(received) == 1:
            return response(event({"reasoning_content": "protocol-private"}),
                            action("run_command", "done", {"command": "verified-once"}))
        if len(received) == 2:
            return response(event({"tool_calls": [call(0, '{"command":"do-not-run"}', name="run_command", id="abort")]}),
                            httpx.ReadError("diagnostic-private"))
        return response(action("submit_result", "deliver", {**submission(version), "task_id": task}))

    with TestClient(service(tmp_path, route(owner), sandbox)) as client:
        base, goal, task, version, queue = prepare(client, sandbox)
        run_until_idle(client, queue)
        assert len(received) == 2 and "model_activity" not in str(workflow(client, base))
        assert "protocol-private" in str(received[1])
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert len(received) == 3 and "do-not-run" not in str(received[2])
        assert [cmd for _, cmd, _ in sandbox.runs] == ["verified-once"]
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1
        metrics = report(client, goal, OPERATOR)["latency"]
        assert "diagnostic-private" not in str(metrics) and "protocol-private" not in str(metrics)
        attempts = [a for a in metrics["attempts"] if a["purpose"] == "task.assigned"]
        assert [a["outcome"] for a in attempts] == ["success", "stream_error", "success"]
        assert all(a["streamed"] and a["max_silence_ms"] >= 0 for a in attempts)
        assert attempts[0]["first_tool_ms"] >= attempts[0]["first_output_ms"] >= 0
        assert metrics["harness"]["streamed_attempts"] == 3
        assert metrics["harness"]["interrupted_streams"] == 1


def test_checked_progress_is_visible_across_retry_without_raw_artifact_names(tmp_path):
    sandbox = MemorySandbox()
    chunks = iter([
        action("create_file", "a", {"path": "private.txt", "content": "private-body"}),
        action("run_command", "b", {"command": "test -s private.txt"}),
        httpx.ReadError("drop"),
    ])
    with TestClient(service(tmp_path, route(lambda _: response(next(chunks))), sandbox)) as client:
        base, goal, task, version, queue = prepare(client, sandbox)
        run_until_idle(client, queue)
        work, = workflow(client, base).values()
        assert work["status"] == "retrying" and work["next_attempt_at"]
        assert work["last_progress"]["at"] and work["last_progress"]["detail"] == "已检查工作区改动。"
        assert "private" not in str(work)
        metrics = report(client, goal, OPERATOR)["latency"]["harness"]
        assert 0 <= metrics["time_to_first_write_seconds"] <= metrics["time_to_first_check_seconds"]
        assert metrics["longest_active_without_progress_seconds"] > 0
        assert metrics["interrupted_streams"] == metrics["stream_failures"]["disconnected"] == 1
        assert "private" not in str(metrics)


def test_json_proxy_cannot_send_tools_to_the_sandbox_without_a_finish_reason(tmp_path):
    sandbox, received = MemorySandbox(), []

    def owner(body):
        received.append(body)
        if len(received) == 1:
            item = call(0, '{"command":"must-not-run"}', name="run_command", id="unfinished")
            message = {"role": "assistant", "content": None, "tool_calls": [item]}
            return httpx.Response(200, json={"choices": [{"message": message}]})
        return response(action("submit_result", "delivery", {**submission(version), "task_id": task}))

    with TestClient(service(tmp_path, route(owner), sandbox)) as client:
        _, _, task, version, queue = prepare(client, sandbox)
        run_until_idle(client, queue)
        assert not sandbox.runs and len(received) == 1
        assert not rows(client, queue, "SELECT * FROM execution_receipts WHERE name='run_command'")
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert len(received) == 2 and "must-not-run" not in str(received[1])
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1
