"""End-to-end scheduling and continuation through operator budget decisions."""
import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import ModelUnavailable, model_request_context
from test_collaboration import OPERATOR, auth, send, setup_team
from test_delegation import ok
from test_delivery_priority import scheduler
from test_goal_lifecycle import assignment
from test_goal_model_limits import configure
from test_harness_recovery import build, due, run_until_idle, service
from test_progress_budget import Windows, event_data, setup
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import submission
from test_work_handoffs import rows
from test_workspace import MemorySandbox


def requests(client, base):
    return ok(client.get(f"{base}/activity", headers=auth(OPERATOR))).get("budget_requests", [])


def extend(client, base, request):
    return ok(client.post(f"{base}/budget-requests/{request['pause_id']}/decision",
                          headers=auth(OPERATOR), json={"decision": "continue"}))


@pytest.mark.parametrize("setting", ["max_goal_reported_tokens", "max_goal_model_seconds"])
def test_one_extension_allows_work_after_a_large_overrun(tmp_path, monkeypatch, setting):
    class Burst(Windows):
        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] != "task.assigned":
                return await super().complete(messages, tools)
            self.calls += 1
            if self.calls == 1:
                if setting == "max_goal_reported_tokens":
                    model_request_context.get()["record_attempt"](
                        {"status": "success", "usage": {"total_tokens": 901}})
                else:
                    queue.runtime._timing_event(model_request_context.get()["turn_id"],
                                                "model.timing", duration_ms=901_000)
                return tool("list_artifacts", "read", {})
            return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})

    configure(monkeypatch, **{setting: 100})
    model, sandbox = Burst("list"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        request, = requests(client, base)
        assert model.calls == 1
        receipt = extend(client, base, request)
        assert extend(client, base, request) == receipt
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.calls == 2
        assert not requests(client, base)
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"
        assert len(event_data(client, queue, "model.admitted")) == 2
        assert not event_data(client, queue, "model.retry_requested")


class Probe:
    def __init__(self):
        self.owner_calls = 0
        self.review_calls = 0

    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        purpose = payload["delivery"]["purpose"]
        if purpose == "task.assigned":
            self.owner_calls += 1
            if self.owner_calls == 1:
                model_request_context.get()["record_attempt"](
                    {"status": "stream_error", "usage": {"total_tokens": 27, "secret": "private"}})
                raise ModelUnavailable("stream was interrupted")
            return tool("submit_result", "deliver", {**submission(self.version), "task_id": self.task})
        if payload.get("review_request"):
            self.review_calls += 1
        return {"role": "assistant", "content": "Noted"}


@pytest.mark.parametrize("setting, cap, expected", [
    # The Lead handles the initial assignment, then the owner uses a second decision.
    ("max_goal_model_decisions", 2, 1),
    ("max_goal_model_decisions", 3, 2),
    ("max_goal_reported_tokens", 27, 1),
])
def test_resource_policy_survives_restart_and_fences_next_decision(tmp_path, monkeypatch, setting, cap, expected):
    configure(monkeypatch, **{setting: cap})
    model, sandbox = Probe(), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.owner_calls == 1
        assert [r["purpose"] for r in rows(client, queue, """
            SELECT s.purpose FROM scheduled_turns s JOIN events USING(turn_id)
            WHERE type='model.admitted' ORDER BY seq""")] == ["message", "task.assigned"]
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert model.owner_calls == expected and not model.review_calls
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == expected - 1
        assert not rows(client, queue, "SELECT * FROM goal_terminal_facts WHERE goal_id=?", (goal,))
        pending, = requests(client, base)
        assert "上限" in pending["reason"] and "private" not in pending["reason"]
        assert client.portal.call(queue._claim_one) is None


def test_cap_applies_before_registration_each_assignment_has_its_own_budget(tmp_path, monkeypatch):
    class Busy:
        calls = 0

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "message" and p["message"]["kind"] == "assignment" and not p.get(
                    "assignment_observer"):
                self.calls += 1
                return tool("list_artifacts", "probe", {})
            return {"role": "assistant", "content": "Noted"}

    configure(monkeypatch, max_goal_model_decisions=1)
    model = Busy()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, *_ = setup_team(client)
        queue = scheduler(client)
        for index in range(2):
            source = assignment(client, base, f"example-{index}")
            run_until_idle(client, queue)
            assert model.calls == index + 1
            pending = requests(client, base)
            assert len(pending) == index + 1
            assert any(item["source_message_id"] == source["message_id"] for item in pending)
            assert not rows(client, queue, "SELECT * FROM goal_terminal_facts")


@pytest.mark.parametrize("setting, limit", [("max_goal_model_decisions", 2), ("max_goal_reported_tokens", 19)])
def test_queued_activation_timeout_consumes_the_queued_assignments_budget(tmp_path, monkeypatch, setting, limit):
    from test_goal_lifecycle import goal, terminate
    from test_harness_queue import Dispatcher

    class Activation(Dispatcher):
        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            if payload.get("next_goal_activation"):
                model_request_context.get()["record_attempt"](
                    {"status": "stream_error", "usage": {"total_tokens": 19}})
            return await super().complete(messages, tools)

    configure(monkeypatch, **{setting: limit})
    model = Activation()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        token = tokens[lead["member_id"]]
        first = goal(client, base, token, assignment(client, base, "First"))
        queued_source = assignment(client, base, "Queued")
        second = goal(client, base, token, queued_source)
        assert second["status"] == "queued"
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert terminate(client, base, OPERATOR, first["goal_id"], 1, "cancelled").is_success
        run_until_idle(client, queue)
        assert model.activation_attempts == 1
        for _ in range(2):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert model.activation_attempts == 1
        history = rows(client, queue, """
            SELECT type FROM events JOIN work_recovery USING(turn_id)
            WHERE source_id=? AND type IN ('model.admitted', 'model.attempt') ORDER BY seq
        """, (queued_source["message_id"],))
        assert [item["type"] for item in history] == ["model.admitted", "model.admitted", "model.attempt"]
        facts = rows(client, queue, "SELECT goal_id, outcome, reason FROM goal_terminal_facts")
        assert [(row["goal_id"], row["outcome"]) for row in facts] == [(first["goal_id"], "cancelled")]
        pending, = requests(client, base)
        assert pending["source_message_id"] == queued_source["message_id"]
        extend(client, base, pending)
        run_until_idle(client, queue)
        assert model.activation_attempts == 2
        assert rows(client, queue, "SELECT status FROM team_goals WHERE id=?",
                    (second["goal_id"],)) == [{"status": "active"}]


def test_crash_during_budget_pause_releases_the_role_for_private_chat(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    model = Windows("list")
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, _, _ = setup_team(client)
        assignment(client, base, "This assignment consumes its first decision")
        queue = scheduler(client)
        turn = client.portal.call(queue._claim_one)[1]
        admit = queue.runtime.model_limits.admit
        assert client.portal.call(admit, queue.runtime, turn, None)
        assert not client.portal.call(admit, queue.runtime, turn, None)
        # Simulate shutdown after recording the pause but before yielding the role.
        request, = requests(client, base)

    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue = scheduler(client)
        sent = send(client, base, OPERATOR, request_id="during-pause", text="Are you there?",
                    recipient_id=lead["member_id"])
        run_until_idle(client, queue)
        assert rows(client, queue, "SELECT status FROM message_deliveries WHERE message_id=?",
                    (sent["message_id"],)) == [{"status": "completed"}]
        assert requests(client, base) == [request]
        extend(client, base, request)
        assert client.portal.call(queue._claim_one)[1] == turn


def test_stop_and_goal_cancellation_commit_together(tmp_path, monkeypatch):
    from collaboration_runtime.teams import TeamConflict

    configure(monkeypatch, max_goal_model_decisions=2)
    model, sandbox = Windows("list"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, _, _ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        request, = requests(client, base)
        path = f"{base}/budget-requests/{request['pause_id']}/decision"

        def fail_close(*args, **kwargs):
            raise TeamConflict("Simulated cancellation conflict")

        with monkeypatch.context() as failure:
            failure.setattr(client.app.state.goal_lifecycle, "_insert_terminal", fail_close)
            assert client.post(path, headers=auth(OPERATOR), json={"decision": "stop"}).status_code == 409
        assert not rows(client, queue, "SELECT outcome FROM goal_terminal_facts")
        assert requests(client, base) == [request]
        assert client.portal.call(queue._claim_one) is None
        stopped = ok(client.post(path, headers=auth(OPERATOR), json={"decision": "stop"}))
        assert stopped["status"] == "cancelled"
        assert not requests(client, base)
        assert rows(client, queue, "SELECT outcome FROM goal_terminal_facts") == [{"outcome": "cancelled"}]


def test_waiting_for_budget_does_not_consume_lead_pickup_deadline(tmp_path, monkeypatch):
    from test_work_handoffs import TimedOut, exhaust_before_dispatch

    configure(monkeypatch, max_goal_model_decisions=5)
    model = TimedOut()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, _, owner, _, tokens, _, model.task, model.version = build(client)
        queue = scheduler(client)
        exhaust_before_dispatch(client, queue)

        def concurrent_request_at_limit():
            turn, = queue.db.execute("SELECT turn_id FROM work_handoffs").fetchone()
            assert not queue.runtime.model_limits.admit(queue.runtime, turn, None)
            with queue.db:
                queue.db.execute("UPDATE work_handoffs SET created_at=0 WHERE outcome='pending'")
                queue.db.execute("UPDATE work_recovery SET next_at=0 WHERE reason='handoff'")

        client.portal.call(concurrent_request_at_limit)
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        request, = requests(client, base)
        assert not model.handoffs
        extend(client, base, request)
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert len(model.handoffs) == 1
        assert rows(client, queue, "SELECT outcome FROM work_handoffs") == [{"outcome": "resumed"}]
        token = tokens[owner["member_id"]]
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"
