"""Optional goal-level resource limits must survive a recovery and apply across roles."""
import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import ModelUnavailable, model_request_context
from test_collaboration import OPERATOR, Sandbox, setup_team
from test_goal_lifecycle import assignment
from test_harness_recovery import build, due, run_until_idle, service
from test_delivery_priority import scheduler
from test_scheduler import current_delivery, tool
from test_task_results import submission
from test_work_handoffs import rows


def configure(monkeypatch, **limits):
    monkeypatch.setattr("collaboration_runtime.api.read_llm_config", lambda: {"runtime": limits})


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
        fact, = rows(client, queue, "SELECT outcome, reason FROM goal_terminal_facts WHERE goal_id=?", (goal,))
        assert fact["outcome"] == "failed" and "上限" in fact["reason"] and "private" not in fact["reason"]
        assert not rows(client, queue, "SELECT * FROM work_recovery WHERE state!='finished'")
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
            fact, = rows(client, queue, "SELECT outcome,reason FROM goal_terminal_facts WHERE source_message_id=?",
                         (source["message_id"],))
            assert fact["outcome"] == "failed" and "上限" in fact["reason"]


@pytest.mark.parametrize("name,value", [("max_goal_model_decisions", -1), ("max_goal_model_decisions", True),
                                       ("max_goal_reported_tokens", 0), ("max_goal_reported_tokens", 0.5)])
def test_invalid_limits_fail_at_startup(tmp_path, monkeypatch, name, value):
    configure(monkeypatch, **{name: value})
    with pytest.raises(ValueError, match=name + " must be a positive integer"):
        with TestClient(service(tmp_path, Probe(), Sandbox())):
            pytest.fail("invalid limit was accepted")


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
        assert {row["goal_id"]: row["outcome"] for row in facts} == {
            first["goal_id"]: "cancelled", second["goal_id"]: "failed"}
        assert "上限" in next(row["reason"] for row in facts if row["goal_id"] == second["goal_id"])
