"""Registration, activation and the first real handoff are distinct obligations."""

import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import ModelUnavailable
from test_clarifications import ask
from test_collaboration import OPERATOR, send, setup_team, snapshot
from test_delegation import key
from test_delivery_priority import scheduler
from test_goal_lifecycle import acceptance, activate, assignment, deliveries, goal, lifecycle, terminate
from test_harness_recovery import build, service, run_until_idle, due
from test_task_results import decision, review, submission, submit
from test_scheduler import Sandbox, current_delivery, tool


class Dispatcher:
    def __init__(self):
        self.calls = []
        self.activation_attempts = 0

    async def complete(self, messages, tools):
        p = current_delivery(messages)
        d = p["delivery"]
        self.calls.append((d["session_id"], d["purpose"], p["message"]["id"],
                           {t["function"]["name"] for t in tools}, p.get("goal_id")))
        if d["purpose"] == "goal.terminal" and messages[-1]["role"] == "user":
            self.activation_attempts += 1
            if self.activation_attempts == 1:
                raise ModelUnavailable("model decision timed out")
            return tool("activate_goal", "activate", {**p["next_goal_activation"], "request_id": key()})
        return {"role": "assistant", "content": "Noted"}


def test_registration_is_only_offered_to_the_lead_for_a_real_assignment(tmp_path):
    model = Dispatcher()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        chat = send(client, base, OPERATOR, request_id=key(), text="能否试一试")
        directed = send(client, base, OPERATOR, request_id=key(), text="交付文档", kind="assignment",
                        mentions=[others[0]["member_id"]])
        run_until_idle(client, scheduler(client))
        assert any(c[2] == chat["message_id"] for c in model.calls)
        assert [(c[0], c[2]) for c in model.calls if "register_goal" in c[3]] == [
            (lead["session_id"], directed["message_id"])]
        assert any(c[0] == others[0]["session_id"] and c[2] == directed["message_id"] for c in model.calls)


def test_lost_assignment_is_redelivered_once_to_the_lead_on_sweep(tmp_path):
    model = Dispatcher()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        source = assignment(client, base, "Start")
        queue = scheduler(client)
        def lose():
            with queue.db:
                queue.db.execute("DELETE FROM message_deliveries WHERE message_id=?", (source["message_id"],))
        client.portal.call(lose)
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert len(model.calls) == 1 and model.calls[0][:3] == (
            lead["session_id"], "message", source["message_id"])


@pytest.mark.parametrize("lost", [False, True])
def test_queued_goal_survives_activation_timeout_then_redelivers_the_brief(tmp_path, lost):
    model = Dispatcher()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        token = tokens[lead["member_id"]]
        first = goal(client, base, token, assignment(client, base, "First"))
        second_message = assignment(client, base, "Second")
        second = goal(client, base, token, second_message)
        assert second["status"] == "queued"
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert terminate(client, base, OPERATOR, first["goal_id"], 1, "cancelled").is_success
        if lost:
            def lose_notice():
                with queue.db:
                    assert queue.db.execute("DELETE FROM message_deliveries WHERE purpose='goal.terminal'").rowcount
            client.portal.call(lose_notice)
            due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert model.activation_attempts == 1
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert model.activation_attempts == 2
        assert lifecycle(client, base, token, second["goal_id"])["goal"]["status"] == "active"
        resumed = [c for c in model.calls if c[1] == "goal.active"]
        assert len(resumed) == 1
        assert resumed[0][2] == second_message["message_id"] and resumed[0][4] == second["goal_id"]
        assert "register_goal" not in resumed[0][3]


@pytest.mark.parametrize(("temporary_block", "confirmation_timeout"), [(False, False), (True, False), (True, True)])
def test_last_answer_unlocks_close_even_after_approval_notice_was_consumed(tmp_path, temporary_block, confirmation_timeout):
    class Closer:
        called = []
        confirmations = 0

        async def complete(self, messages, tools):
            if not tools:
                self.confirmations += 1
                if confirmation_timeout:
                    raise ModelUnavailable("model decision timed out")
                return {"role": "assistant", "content": "Confirmed"}
            payload = current_delivery(messages)
            if payload.get("goal_close_ready"):
                self.called.append(payload["delivery"]["session_id"])
                return tool("close_goal", "close", {
                    "goal_id": goal_id, "expected_revision": 2, "request_id": key(),
                    "outcome": "completed", "final_version_ids": [version["version_id"]]})
            return {"role": "assistant", "content": "Noted"}

    model = Closer()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal_id, task, version = build(client)
        lead_token = tokens[lead["member_id"]]
        owner_token = tokens[owner["member_id"]]
        result = acceptance(client, base, lead_token, goal_id, 1, [("result", task)])
        assert result.is_success, result.text
        notice = next(item for item in deliveries(client, base, owner_token) if item["purpose"] == "task.assigned")
        question = ask(client, owner, key(), notice["message_id"], "是否交付这个格式？")
        endpoint = f"{base}/tasks/{task}"
        sub = submit(client, endpoint, owner_token, submission(version))
        assert sub.is_success, sub.text
        approved = review(client, endpoint, tokens[reviewer["member_id"]], sub.json()["submission_id"], decision())
        assert approved.is_success, approved.text
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert not model.called
        assert not lifecycle(client, base, lead_token, goal_id)["close_preview"]["confirmation"]
        answer = send(client, base, OPERATOR, request_id=key(), text="可以", reply_to=question["question"]["question_id"])
        if temporary_block:
            def make_ready():
                with queue.db:
                    queue.runtime.recovery.next_sweep = 0
                    queue.runtime.recovery.maintain()
                    assert queue.db.execute("SELECT 1 FROM message_deliveries "
                                            "WHERE purpose='goal.close_ready' AND status='pending'").fetchone()
            client.portal.call(make_ready)
            extra = ask(client, owner, key(), answer["message_id"], "需要附上使用说明吗？")
            assert not lifecycle(client, base, lead_token, goal_id)["close_preview"]["confirmation"]
            run_until_idle(client, queue)
            assert not model.called
            send(client, base, OPERATOR, request_id=key(), text="不需要", reply_to=extra["question"]["question_id"])
        assert lifecycle(client, base, lead_token, goal_id)["close_preview"]["confirmation"]
        for _ in range(2):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert model.called == [lead["session_id"]]
        assert model.confirmations == 1

        def outcome():
            return queue.db.execute("""
                SELECT t.status, t.reply, w.state,
                       (SELECT COUNT(*) FROM events WHERE turn_id=t.id AND type='model.failed')
                FROM turns t JOIN work_recovery w ON t.id=w.turn_id
                JOIN execution_checkpoints c ON t.id=c.turn_id WHERE c.phase='goal_confirmation'
            """).fetchone()

        status, reply, state, failures = client.portal.call(outcome)
        assert (status, state, failures) == ("completed", "finished", int(confirmation_timeout))
        assert reply == ("目标已完成。" if confirmation_timeout else "Confirmed")
        assert snapshot(client, base, OPERATOR)["goals"][0]["status"] == "completed"


def test_queued_registration_on_last_step_cannot_block_active_handoff(tmp_path):
    class Register(Dispatcher):
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "message" and p["message"]["id"] == second["message_id"]:
                return tool("register_goal", "register", {
                    "request_id": key(), "source_message_id": second["message_id"]})
            return await super().complete(messages, tools)

    model = Register()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        token = tokens[lead["member_id"]]
        first = goal(client, base, token, assignment(client, base, "First"))
        second = assignment(client, base, "Second")
        queue = scheduler(client)
        queue.runtime.max_steps = 1
        run_until_idle(client, queue)
        queued = next(g for g in snapshot(client, base, OPERATOR)["goals"]
                      if g["source_message_id"] == second["message_id"])
        assert queued["status"] == "queued"
        queue.runtime.max_steps = 20
        assert terminate(client, base, OPERATOR, first["goal_id"], 1, "cancelled").is_success
        for _ in range(2):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert lifecycle(client, base, token, queued["id"])["goal"]["status"] == "active"
        assert len([c for c in model.calls if c[1] == "goal.active"]) == 1
        records = client.portal.call(lambda: [tuple(r) for r in queue.db.execute("""
            SELECT s.purpose,t.status,w.state,w.action_key FROM work_recovery w
            JOIN scheduled_turns s USING(turn_id) JOIN turns t ON t.id=s.turn_id
            WHERE w.source_id=? AND s.purpose IN ('message','goal.active') ORDER BY w.rowid""",
            (second["message_id"],))])
        assert records[0][:3] == ("message", "completed", "finished")
        assert len(records) == 2 and records[0][3] != records[1][3]


@pytest.mark.parametrize(("before_wait", "interrupt"), [
    (1, "before_retry"), (1, "in_flight_failure"), (1, "in_flight_reply"),
    (2, "between_sweeps"), (3, "exhausted"),
])
def test_temporary_close_block_cannot_reset_recovery(tmp_path, before_wait, interrupt):
    from collaboration_runtime.collaboration import MessageInput, QuestionInput
    from collaboration_runtime.local_auth import OPERATOR_ID, Principal

    def interrupt_closure():
        chat = queue.collaboration
        actor = chat.auth.member(owner["session_id"])
        note = chat.send_message(actor.team_id, Principal(OPERATOR_ID), MessageInput(
            request_id=key(), text="确认交付格式", recipient_id=actor.id, goal_id=gid))
        return chat.ask_human(actor.team_id, actor, QuestionInput(
            request_id=key(), source_message_id=note["message_id"], text="保留原格式吗？"))

    class NoClosure:
        attempts = 0
        question = None

        async def complete(self, messages, tools):
            if current_delivery(messages).get("goal_close_ready"):
                self.attempts += 1
                if self.attempts == 1 and interrupt.startswith("in_flight"):
                    self.question = interrupt_closure()
                    if interrupt == "in_flight_reply":
                        return tool("run_command", "obsolete", {"command": "late"})
                raise ModelUnavailable("model decision timed out")
            return {"role": "assistant", "content": "Noted"}

    model, sandbox = NoClosure(), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, gid, task, version = build(client)
        lead_token = tokens[lead["member_id"]]
        assert acceptance(client, base, lead_token, gid, 1, [("result", task)]).is_success
        endpoint = f"{base}/tasks/{task}"
        submitted = submit(client, endpoint, tokens[owner["member_id"]], submission(version))
        assert submitted.is_success
        assert review(client, endpoint, tokens[reviewer["member_id"]],
                      submitted.json()["submission_id"], decision()).is_success
        queue = scheduler(client)
        digest = lifecycle(client, base, lead_token, gid)["close_preview"]["confirmation"]
        for _ in range(before_wait):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert model.attempts == before_wait
        assert sandbox.commands == []
        question = model.question or client.portal.call(interrupt_closure)
        assert not lifecycle(client, base, lead_token, gid)["close_preview"]["confirmation"]
        if interrupt == "between_sweeps":
            client.portal.call(setattr, queue.runtime.recovery, "next_sweep", float("inf"))
        due(client, queue, sweep=interrupt != "between_sweeps")
        run_until_idle(client, queue)
        assert model.attempts == before_wait

        def closure_plans():
            return [tuple(row) for row in queue.db.execute("""
                SELECT state, attempts FROM work_recovery WHERE json_extract(action_key, '$[1]')='close'
            """)]

        assert client.portal.call(closure_plans) == [
            ("waiting_human" if before_wait < 3 else "blocked", before_wait - 1)]
        send(client, base, OPERATOR, request_id=key(), text="是", reply_to=question["question"]["question_id"])
        assert digest and digest == lifecycle(client, base, lead_token, gid)["close_preview"]["confirmation"]
        for _ in range(4):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert model.attempts == 3
        assert client.portal.call(closure_plans) == [("blocked", 2)]
        assert acceptance(client, base, lead_token, gid, 2, [("revised", task)]).is_success
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert model.attempts == 4


def test_activation_question_binds_running_work_even_when_the_original_brief_is_waiting(tmp_path):
    class AskOnActivation:
        resumed = []
        asked = False

        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            purpose = payload["delivery"]["purpose"]
            if purpose == "goal.active" and not self.asked:
                self.asked = True
                reply = tool("ask_human", "second", {
                    "request_id": key(), "source_message_id": brief["message_id"], "text": "第二问"})
                reply["tool_calls"] += tool("run_command", "late", {"command": "late"})["tool_calls"]
                return reply
            if purpose == "clarification.resume":
                self.resumed.append((payload.get("work_purpose"), payload["source_message"]["id"]))
            return {"role": "assistant", "content": "Noted"}

    model, sandbox = AskOnActivation(), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, _, tokens = setup_team(client)
        token = tokens[lead["member_id"]]
        first = goal(client, base, token, assignment(client, base, "First"))
        brief = assignment(client, base, "Second")
        second = goal(client, base, token, brief)
        pending_id = ask(client, lead, key(), brief["message_id"], "第一问")["question"]["question_id"]
        assert terminate(client, base, OPERATOR, first["goal_id"], 1, "cancelled").is_success
        assert activate(client, base, token, second["goal_id"]).is_success
        queue = scheduler(client)
        run_until_idle(client, queue)
        questions = client.portal.call(lambda: dict(queue.db.execute(
            "SELECT question_id, work_purpose FROM human_questions WHERE answer_message_id IS NULL")))
        assert len(questions) == 2 and questions.pop(pending_id) == "message"
        question_id, purpose = questions.popitem()
        assert purpose == "goal.active"
        assert sandbox.commands == []
        send(client, base, OPERATOR, request_id=key(), text="只答第二问", reply_to=question_id)
        run_until_idle(client, queue)
        assert model.resumed == [("goal.active", brief["message_id"])]
        assert client.portal.call(queue.runtime.collaboration.question_waiting, pending_id)


@pytest.mark.parametrize("source", [
    "goal.close_ready", "task.approved", "separate", "deferred", "late_tool", "spent_timeout", "spent_tool",
])
def test_lead_reads_answers_before_closing_even_with_a_due_retry(tmp_path, source):
    from collaboration_runtime.collaboration import MessageInput
    from collaboration_runtime.local_auth import OPERATOR_ID, Principal

    spent = source in ("spent_timeout", "spent_tool")
    delayed = spent or source in ("deferred", "late_tool")

    class Closing:
        interrupted = False
        timeouts = 0
        asked = False
        closed = 0

        async def complete(self, messages, tools):
            if not tools:
                return {"role": "assistant", "content": "Confirmed"}
            p = current_delivery(messages)
            purpose = p["delivery"]["purpose"]
            if delayed and purpose == "message.correction":
                if messages[-1]["role"] == "tool":
                    refused.append(not json.loads(messages[-1]["content"])["ok"])
                    return {"role": "assistant", "content": "Noted"}
                states.extend(queue.db.execute("""SELECT w.state FROM work_recovery w JOIN scheduled_turns s
                    USING(turn_id) WHERE s.purpose='clarification.resume'""").fetchone())
                return tool("close_goal", "too-early", {
                    "goal_id": gid, "expected_revision": 2, "request_id": key(),
                    "outcome": "completed", "final_version_ids": [version["version_id"]]})
            if purpose == "clarification.resume":
                if delayed and not self.interrupted:
                    self.interrupted = True
                    queue.collaboration.send_message(base.split('/')[-1], Principal(OPERATOR_ID), MessageInput(
                        request_id=key(), kind="correction", reply_to=brief, text="更正交付标题",
                        mentions=[lead["member_id"]]))
                    if source in ("late_tool", "spent_tool"):
                        return tool("run_command", "obsolete", {"command": "late"})
                    raise ModelUnavailable("model decision timed out")
                consumed.append((p["answers"][-1]["text"], p.get("work_purpose"), bool(p.get("goal_close_ready"))))
                if len(consumed) == 1:
                    return tool("ask_human", "second", {
                        "request_id": key(), "source_message_id": p["message"]["id"], "text": "哪类材料？"})
            if p.get("goal_close_ready"):
                if self.timeouts < (2 if spent else 1):
                    self.timeouts += 1
                    raise ModelUnavailable("model decision timed out")
                if not self.asked and source != "separate":
                    self.asked = True
                    asked_on.append(purpose)
                    return tool("ask_human", "first", {
                        "request_id": key(), "source_message_id": brief, "text": "需要补充材料吗？"})
                self.closed += 1
                return tool("close_goal", "close", {
                    "goal_id": gid, "expected_revision": 2, "request_id": key(),
                    "outcome": "completed", "final_version_ids": [version["version_id"]]})
            return {"role": "assistant", "content": "Noted"}

    model, consumed, asked_on = Closing(), [], []
    refused, states = [], []
    sandbox = Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, gid, task, version = build(client)
        brief = snapshot(client, base, OPERATOR)["goals"][0]["source_message_id"]
        lead_token = tokens[lead["member_id"]]
        assert acceptance(client, base, lead_token, gid, 1, [("result", task)]).is_success
        endpoint = f"{base}/tasks/{task}"
        submitted = submit(client, endpoint, tokens[owner["member_id"]], submission(version))
        assert submitted.is_success
        assert review(client, endpoint, tokens[reviewer["member_id"]],
                      submitted.json()["submission_id"], decision()).is_success
        queue = scheduler(client)

        def pending():
            return [r[0] for r in queue.db.execute("""
                SELECT question_id FROM human_questions WHERE answer_message_id IS NULL AND closed_at IS NULL""")]

        def sweep():
            due(client, queue, sweep=True)
            run_until_idle(client, queue)

        if source == "goal.close_ready":
            def consumed_notice():
                with queue.db:
                    queue.db.execute("""INSERT OR IGNORE INTO consumed_notices
                        SELECT event_id, session_id, purpose FROM message_deliveries WHERE purpose='task.approved'""")
                    queue.db.execute("UPDATE message_deliveries SET status='completed' WHERE purpose='task.approved'")
            client.portal.call(consumed_notice)
        sweep()
        if spent:
            sweep()
        assert model.timeouts == (2 if spent else 1)
        if source == "separate":
            note = send(client, base, OPERATOR, request_id=key(), text="核对范围",
                        recipient_id=lead["member_id"], goal_id=gid)
            ask(client, lead, key(), note["message_id"], "需要补充材料吗？")
        sweep()
        expected_origin = "task.approved" if delayed else source
        assert asked_on == ([] if source == "separate" else [expected_origin])
        first, = client.portal.call(pending)
        send(client, base, OPERATOR, request_id=key(), text="需要，请先补充材料", reply_to=first)
        for _ in range(3):
            sweep()
        if delayed:
            assert states == ["blocked" if spent else "waiting_human"]
            assert refused == [True]
            assert sandbox.commands == []
        if spent:
            assert not consumed and not model.closed
            assert lifecycle(client, base, lead_token, gid)["goal"]["status"] == "active"
            remaining = client.portal.call(lambda: [tuple(row) for row in queue.db.execute("""
                SELECT w.state,w.attempts,w.next_at,d.status FROM work_recovery w
                JOIN scheduled_turns s USING(turn_id)
                JOIN message_deliveries d USING(event_id,session_id,purpose)
                WHERE s.purpose='clarification.resume'""")])
            assert remaining == [("blocked", 2, None, "completed" if source == "spent_tool" else "failed")]
            assert terminate(client, base, OPERATOR, gid, 2, "cancelled").is_success
            return
        expected = (None, False) if source == "separate" else ("goal.close_ready", True)
        assert consumed == [("需要，请先补充材料", *expected)]
        assert model.closed == 0
        assert lifecycle(client, base, lead_token, gid)["goal"]["status"] == "active"
        second, = client.portal.call(pending)
        send(client, base, OPERATOR, request_id=key(), text="原有材料已满足，确认交付", reply_to=second)
        for _ in range(3):
            sweep()
        assert consumed == [("需要，请先补充材料", *expected), ("原有材料已满足，确认交付", *expected)]
        assert model.closed == 1
        assert snapshot(client, base, OPERATOR)["goals"][0]["status"] == "completed"
        counts = client.portal.call(lambda: tuple(queue.db.execute("""
            SELECT COUNT(DISTINCT action_key), MAX(attempts), COUNT(*) FROM work_recovery
            WHERE json_extract(action_key,'$[1]')='close'""").fetchone()))
        assert counts == (1, 2 if delayed else 1, 1 if source == "separate" else 3)


@pytest.mark.parametrize("timeout", [False, True])
def test_lead_cannot_commit_closure_before_consuming_a_correction(tmp_path, timeout):
    class Lead:
        seen = []
        retried = False

        async def complete(self, messages, tools):
            if tools:
                p = current_delivery(messages)
                purpose = p["delivery"]["purpose"]
                if purpose == "clarification.correction" and timeout and not self.retried:
                    self.retried = True
                    raise ModelUnavailable("model decision timed out")
                if purpose.startswith("clarification."):
                    self.seen.append((purpose, p["message"]["text"]))
                if p.get("goal_close_ready"):
                    self.seen.append(("close", ""))
                    return tool("close_goal", "close", {
                        "goal_id": gid, "expected_revision": 2, "request_id": key(),
                        "outcome": "completed", "final_version_ids": [version["version_id"]]})
            return {"role": "assistant", "content": "Noted"}

    model = Lead()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, gid, task, version = build(client)
        lead_token = tokens[lead["member_id"]]
        assert acceptance(client, base, lead_token, gid, 1, [("result", task)]).is_success
        endpoint = f"{base}/tasks/{task}"
        submitted = submit(client, endpoint, tokens[owner["member_id"]], submission(version))
        assert submitted.is_success
        assert review(client, endpoint, tokens[reviewer["member_id"]],
                      submitted.json()["submission_id"], decision()).is_success
        queue = scheduler(client)
        note = send(client, base, OPERATOR, request_id=key(), text="核对范围",
                    recipient_id=lead["member_id"], goal_id=gid)
        question = ask(client, lead, key(), note["message_id"], "需要补充材料吗？")
        answer = send(client, base, OPERATOR, request_id=key(), text="需要", reply_to=question["question"]["question_id"])
        send(client, base, OPERATOR, request_id=key(), text="更正，原材料已齐", reply_to=answer["message_id"])
        result = terminate(client, base, lead_token, gid, 2, "completed", final_version_ids=[version["version_id"]])
        assert result.status_code == 409, result.text
        for _ in range(3):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert model.retried == timeout
        assert model.seen == [("clarification.resume", "需要"), ("clarification.correction", "更正，原材料已齐"),
                              ("close", "")]
        assert snapshot(client, base, OPERATOR)["goals"][0]["status"] == "completed"
