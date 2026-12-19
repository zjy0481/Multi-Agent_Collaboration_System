"""A failed decision must leave an accountable, bounded next action."""
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import ModelUnavailable
from test_collaboration import OPERATOR, auth, snapshot
from test_delegation import action, context, create, ok, terms
from test_delivery_priority import scheduler
from test_goal_lifecycle import assignment, goal as register_goal, terminate
from test_harness_recovery import build, due, run_until_idle, service, workflow
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import decision, publish, register, submission, submit


def rows(client, queue, query, params=()):
    return client.portal.call(lambda: [dict(r) for r in queue.db.execute(query, params)])


def sweep(client, queue, rounds=3):
    for _ in range(rounds):
        due(client, queue, sweep=True)
        run_until_idle(client, queue)


class TimedOut:
    def __init__(self, stage="owner", response="resume"):
        self.stage = stage
        self.response = response
        self.failures = 0
        self.handoffs = []
        self.resumed = []
        self.owner_calls = 0

    async def complete(self, messages, tools):
        p = current_delivery(messages)
        purpose = p["delivery"]["purpose"]
        if purpose == "task.replan":
            self.handoffs.append((p, {t["function"]["name"] for t in tools}))
            if self.response == "resume":
                return tool("resume_work", "focus", {"next_step": "Check just the pinned version and submit."})
            if self.response == "timeout":
                raise ModelUnavailable("model request timed out")
            return {"role": "assistant", "content": "I will look into that."}
        if purpose == "task.assigned":
            self.owner_calls += 1
            if self.owner_calls == 1:
                return tool("run_command", "check", {"command": "one check"})
        if ((self.stage == "owner" and purpose == "task.assigned")
                or (self.stage == "review" and p.get("review_request"))):
            if self.failures < 3:
                self.failures += 1
                raise ModelUnavailable("model request timed out SECRET-DIAGNOSTICS")
            self.resumed.append(messages)
        if purpose == "task.assigned":
            return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})
        if p.get("review_request"):
            sub = p["review_request"]["submission"]
            return tool("review_result", "accept", {**decision(), "task_id": self.task,
                                                     "submission_id": sub["id"]})
        return {"role": "assistant", "content": "Noted"}


@pytest.mark.parametrize("stage", ["owner", "review"])
def test_timeout_handoff_reaches_acceptance_from_same_checkpoint(tmp_path, stage):
    model, sandbox = TimedOut(stage), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        sweep(client, queue)
        assert model.failures == 3 and len(model.handoffs) == 1
        payload, tools = model.handoffs[0]
        assert "resume_work" in tools
        assert payload["delivery"]["session_id"] == lead["session_id"]
        assert payload["blocker"]["stage"] == stage
        assert "SECRET-DIAGNOSTICS" not in json.dumps(payload)
        assert len(model.resumed) == 1
        assert "Check just the pinned version" in json.dumps(model.resumed[0])
        assert [cmd for _, cmd in sandbox.commands] == ["one check"]
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1
        task = ok(client.get(f"{base}/tasks/{model.task}", headers=auth(tokens[owner["member_id"]])))
        assert task["status"] == "accepted"
        assert not rows(client, queue, "SELECT * FROM work_recovery WHERE state='blocked'")


@pytest.mark.parametrize("response", ["text", "timeout"])
def test_lead_failure_is_finite_and_visible_across_restart(tmp_path, response):
    model = TimedOut(response=response)
    for first in (True, False):
        with TestClient(service(tmp_path, model, Sandbox())) as client:
            if first:
                base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
            queue = scheduler(client)
            sweep(client, queue, rounds=7)
            assert len(model.handoffs) == 3
            assert len({p["delivery"]["event_id"] for p, _ in model.handoffs}) == 1
            assert model.owner_calls == 4
            entry, = workflow(client, base).values()
            assert entry["status"] == "blocked"
            assert "失败" in entry["detail"] and "SECRET" not in str(entry)
            assert rows(client, queue, "SELECT state FROM work_recovery WHERE json_extract(action_key,'$[1]')='replan'") == [{"state": "blocked"}]
            assert not rows(client, queue, "SELECT id FROM task_submissions")


def test_lead_can_replan_own_review_without_bypassing_review(tmp_path):
    model = TimedOut(stage="review")
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        owner = others[0]
        model.task = register(client, base, lead["member_id"], tokens, goal,
                              terms(owner["member_id"], lead["member_id"]))
        model.version = publish(client, base, owner, [lead], b"v1")
        queue = scheduler(client)
        sweep(client, queue)
        assert len(model.handoffs) == 1 and len(model.resumed) == 1
        assert len(rows(client, queue, "SELECT * FROM task_reviews")) == 1
        assert not any("重排" in m["text"] for m in snapshot(client, base, OPERATOR)["messages"])


def exhaust_before_dispatch(client, queue):
    from test_delivery_priority import run_one
    sweep(client, queue, rounds=2)
    due(client, queue, sweep=True)
    client.portal.call(run_one, queue)
    notices = rows(client, queue, "SELECT * FROM message_deliveries WHERE purpose='task.replan'")
    assert len(notices) == 1 and notices[0]["status"] == "pending"


def test_lost_notification_rebuilt_once_unless_task_already_submitted(tmp_path):
    model = TimedOut()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        exhaust_before_dispatch(client, queue)

        def lose_transport():
            with queue.db:
                queue.db.execute("DELETE FROM message_deliveries WHERE purpose='task.replan'")
        client.portal.call(lose_transport)
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert len(model.handoffs) == 1 and len(model.resumed) == 1
        assert len(rows(client, queue, "SELECT * FROM collaboration_events WHERE type='task.replan'")) == 1


def test_external_submission_retires_pending_replan(tmp_path):
    model = TimedOut()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        exhaust_before_dispatch(client, queue)
        ok(submit(client, f"{base}/tasks/{model.task}", tokens[owner["member_id"]], submission(model.version)))
        sweep(client, queue, rounds=1)
        assert not model.handoffs and not model.resumed
        assert not rows(client, queue, "SELECT * FROM work_recovery WHERE state='blocked'")


def test_budget_exhaustion_freezes_failure_after_recheck_and_releases_queue(tmp_path):
    model = TimedOut(response="text")
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        sweep(client, queue, rounds=5)
        assert rows(client, queue, "SELECT status FROM team_goals") == [{"status": "active"}]

        def expire():
            with queue.db:
                queue.db.execute("UPDATE work_recovery SET updated_at=0 WHERE reason='exhausted'")
            queue.runtime.recovery.next_sweep = 0
        client.portal.call(expire)
        sweep(client, queue)
        facts = rows(client, queue, "SELECT * FROM goal_terminal_facts")
        assert len(facts) == 1 and facts[0]["outcome"] == "failed" and facts[0]["actor_kind"] == "host"
        assert "SECRET" not in str(facts)
        assert rows(client, queue, "SELECT status FROM team_goals") == [{"status": "failed"}]
        assert len(model.handoffs) == 3
        assert "次数已耗尽" not in facts[0]["reason"]


def test_lead_and_operator_see_execution_in_addition_to_business_state(tmp_path):
    model = TimedOut()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        exhaust_before_dispatch(client, queue)
        view = ok(client.get(f"{base}/tasks/{model.task}", headers=auth(tokens[lead["member_id"]])))
        assert view["status"] == "ready"
        task, = ok(client.get(base + "/delivery-requests", headers=auth(OPERATOR)))["tasks"]
        assert "execution" in task and "execution" in view
        assert task["execution"] == view["execution"]
        assert task["execution"]["status"] == "replanning" and "负责人" in task["execution"]["detail"]
        assert "SECRET" not in str(task) and "one check" not in str(task)
        entry, = workflow(client, base).values()
        assert entry["status"] == "replanning"
        assert model.task not in json.dumps(entry)
        run_until_idle(client, queue)
        task, = ok(client.get(base + "/delivery-requests", headers=auth(OPERATOR)))["tasks"]
        assert task["status"] == "accepted" and not task.get("execution")


@pytest.mark.parametrize("revision", [False, True])
def test_manual_retry_cannot_race_pending_coordinator_or_revision(tmp_path, revision):
    model = TimedOut(response="text")
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        exhaust_before_dispatch(client, queue)
        if revision:
            create(client, base, tokens[lead["member_id"]], goal, terms(owner["member_id"], reviewer["member_id"],
                   deliverables=["revised output"]), task_id=model.task, base_revision=1)
            run_until_idle(client, queue)
        origin, = rows(client, queue, "SELECT turn_id,session_id,reason FROM work_recovery WHERE reason IN ('handoff','revision')")
        assert origin["reason"] == ("revision" if revision else "handoff")
        url = f"/v1/sessions/{origin['session_id']}/turns/{origin['turn_id']}/retry"
        assert client.post(url, headers=auth(OPERATOR)).status_code == 409
        assert not rows(client, queue, "SELECT * FROM turns WHERE status='recoverable'")


def test_withdrawn_revision_releases_the_wait_without_replaying_the_owner(tmp_path):
    model, sandbox = TimedOut(response="text"), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        exhaust_before_dispatch(client, queue)
        token = tokens[lead["member_id"]]
        proposal = create(client, base, token, goal, terms(owner["member_id"], reviewer["member_id"],
                          deliverables=["smaller artifact"]), task_id=model.task, base_revision=1)
        run_until_idle(client, queue)
        state = "SELECT reason FROM work_recovery WHERE json_extract(action_key,'$[1]')='owner'"
        assert rows(client, queue, state) == [{"reason": "revision"}]
        ok(action(client, proposal["proposal_id"], token, "withdraw", reason="Scope cannot be changed"))
        sweep(client, queue)
        assert rows(client, queue, state) == [{"reason": "exhausted"}]
        assert len(model.handoffs) == 1 and len(sandbox.commands) == 1


def age_exhaustion(client, queue):
    def expire():
        with queue.db:
            queue.db.execute("UPDATE work_recovery SET updated_at=0 WHERE reason='exhausted'")
        queue.runtime.recovery.next_sweep = 0
    client.portal.call(expire)


def test_exhausted_required_revision_confirmation_does_not_leave_permanent_wait(tmp_path):
    class NoConfirmation(TimedOut):
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "delegation.proposal":
                raise ModelUnavailable("model request timed out")
            return await super().complete(messages, tools)

    model, sandbox = NoConfirmation(response="text"), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        exhaust_before_dispatch(client, queue)
        create(client, base, tokens[lead["member_id"]], goal,
               terms(owner["member_id"], reviewer["member_id"], deliverables=["minimal output"]),
               task_id=model.task, base_revision=1)
        sweep(client, queue, rounds=5)
        assert rows(client, queue, """SELECT * FROM work_recovery WHERE reason='exhausted'
                    AND json_extract(action_key,'$[1]')='confirm'""")
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        sweep(client, queue)
        age_exhaustion(client, queue)
        sweep(client, queue)
        assert rows(client, queue, "SELECT status FROM team_goals") == [{"status": "failed"}]
        assert len(sandbox.commands) == 1 and not model.resumed
        assert len(rows(client, queue, "SELECT * FROM delegation_revisions")) == 1


@pytest.mark.parametrize("queued", [False, True])
def test_unavailable_lead_freezes_failure_even_before_activation_or_registration(tmp_path, queued):
    from test_collaboration import setup_team

    class NoLead:
        attempts = 0

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if (p.get("next_goal_activation", {}).get("goal_id") == target if queued else
                    p["message"]["id"] == source["message_id"]):
                self.attempts += 1
                raise ModelUnavailable("model request timed out SECRET")
            return {"role": "assistant", "content": "Noted"}

    model = NoLead()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        token = tokens[lead["member_id"]]
        if queued:
            first = register_goal(client, base, token, assignment(client, base, "First"))
        source = assignment(client, base, "Must not stall")
        target = register_goal(client, base, token, source)["goal_id"] if queued else None
        queue = scheduler(client)
        run_until_idle(client, queue)
        if queued:
            ok(terminate(client, base, OPERATOR, first["goal_id"], 1, "cancelled"))
        sweep(client, queue, rounds=5)
        assert model.attempts == 3
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue = scheduler(client)
        age_exhaustion(client, queue)
        sweep(client, queue)
        fact, = rows(client, queue, "SELECT * FROM goal_terminal_facts WHERE source_message_id=?",
                     (source["message_id"],))
        assert fact["goal_id"] == target and fact["actor_kind"] == "host"
        assert fact["outcome"] == "failed" and "SECRET" not in str(fact)
        assert model.attempts == 3
        if queued:
            assert rows(client, queue, "SELECT status FROM team_goals WHERE id=?", (target,)) == [{"status": "failed"}]
        else:
            current = ok(client.get(base + "/activity", headers=auth(OPERATOR)))
            assert current["assignments"][source["message_id"]] == "registration_failed"
            assert current["workflow"][source["message_id"]]["status"] == "finished"


def test_unclaimed_handoff_has_a_visible_deadline_and_expires_once(tmp_path):
    model = TimedOut()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        exhaust_before_dispatch(client, queue)
        entry, = workflow(client, base).values()
        assert entry["status"] == "replanning" and entry.get("expires_at")
        assert not entry["next_attempt_at"]

        def no_capacity_until_deadline():
            with queue.db:
                queue.db.execute("UPDATE work_recovery SET next_at=0 WHERE reason='handoff'")
                queue.runtime.recovery.next_sweep = 0
                queue.runtime.recovery.maintain()
        client.portal.call(no_capacity_until_deadline)
        sweep(client, queue)
        assert not model.handoffs and not model.resumed
        assert rows(client, queue, "SELECT outcome FROM work_handoffs") == [{"outcome": "failed"}]
        age_exhaustion(client, queue)
        sweep(client, queue)
        assert rows(client, queue, "SELECT status FROM team_goals") == [{"status": "failed"}]


def test_nonretryable_provider_error_does_not_park_the_goal_forever(tmp_path):
    from collaboration_runtime.model import ModelError

    class BadResponse:
        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] == "task.assigned":
                raise ModelError("invalid response with PRIVATE details")
            return {"role": "assistant", "content": "Noted"}

    with TestClient(service(tmp_path, BadResponse(), Sandbox())) as client:
        base, *_ = build(client)
        queue = scheduler(client)
        sweep(client, queue)
        row, = rows(client, queue, "SELECT * FROM work_recovery WHERE json_extract(action_key,'$[1]')='owner'")
        assert row["reason"] == "exhausted" and row["next_at"] is None
        assert not rows(client, queue, "SELECT * FROM events WHERE type='model.retry_requested'")
        assert "PRIVATE" not in str(workflow(client, base))
