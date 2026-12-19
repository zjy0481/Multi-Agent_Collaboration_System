"""An answer or approval must continue the exact work, including after a restart."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.git_approvals import GitApprovals
from collaboration_runtime.model import ModelUnavailable
from test_collaboration import OPERATOR, auth, bootstrap, send, setup_team, snapshot
from test_delegation import key
from test_delivery_priority import scheduler
from test_git_approvals import FileSandbox, approvals, decision_payload, prepare_target, read_ref
from test_harness_approval import TaskPush
from test_harness_effects import Files
from test_harness_recovery import build, due, run_until_idle, service
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import decision, submission


class Owner:
    def __init__(self):
        self.calls = []

    async def complete(self, messages, tools):
        p = current_delivery(messages)
        d = p["delivery"]
        if p.get("work_purpose", d["purpose"]) == "task.assigned":
            self.calls.append(d["purpose"])
            n = len(self.calls)
            if n in (1, 4):
                return tool("publish_artifact", f"pub-{n}", {
                    "path": "draft.txt", "reader_session_ids": self.readers})
            if n in (2, 5):
                return tool("send_message", f"info-{n}", {
                    "kind": "progress", "request_id": key(), "text": "已准备初版"})
            if n == 3:
                return tool("ask_human", "wait", {
                    "source_message_id": p["task"]["source_message_id"], "text": "使用周一吗？"})
            if n == 6:
                return tool("submit_result", "submit", {**submission(self.version), "task_id": p["task"]["id"]})
        return {"role": "assistant", "content": "Noted"}


def stop_during_wait(client, queue, monkeypatch, operation):
    """Stop after the domain transaction and before writing the tool receipt."""
    finish = queue.runtime._complete_tool
    stopped = []

    def stop(turn, step, position, name, call_id, result, *args, **kwargs):
        if name == operation and result["ok"]:
            stopped.append(turn.id)
            raise asyncio.CancelledError()
        return finish(turn, step, position, name, call_id, result, *args, **kwargs)

    monkeypatch.setattr(queue.runtime, "_complete_tool", stop)

    async def run():
        while job := queue._claim_one():
            queue.runtime.launch(*job)
            try:
                await queue.runtime.active[job[0]].task
            except asyncio.CancelledError:
                break

    client.portal.call(run)
    assert len(stopped) == 1
    return stopped[0]


@pytest.mark.parametrize("crash", ["none", "before_answer", "after_answer"])
def test_wait_releases_role_and_preserves_effects_and_budget(tmp_path, monkeypatch, crash):
    model, sandbox = Owner(), Files()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, task, model.version = build(client)
        model.readers = [lead["session_id"], reviewer["session_id"]]
        queue = scheduler(client)
        if crash == "none":
            run_until_idle(client, queue)
        else:
            stop_during_wait(client, queue, monkeypatch, "ask_human")
        question, = snapshot(client, base, OPERATOR)["questions"]
        assert model.calls == ["task.assigned"] * 3
        answer = dict(request_id=key(), text="是", reply_to=question["question_id"])
        if crash == "after_answer":
            send(client, base, OPERATOR, **answer)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        if crash != "after_answer":
            run_until_idle(client, queue)
            assert model.calls == ["task.assigned"] * 3
            send(client, base, OPERATOR, **answer)
        run_until_idle(client, queue)
        assert model.calls == ["task.assigned"] * 3 + ["clarification.resume"] * 3
        assert len(snapshot(client, base, OPERATOR)["questions"]) == 1

        def verify():
            db = queue.db
            assert db.execute("SELECT count(*) FROM task_submissions WHERE task_id=?", (task,)).fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM artifact_versions WHERE source_path='draft.txt'").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM team_messages WHERE text='已准备初版'").fetchone()[0] == 1
            assert not db.execute("SELECT 1 FROM work_recovery WHERE session_id=? AND state!='finished'",
                                  (owner["session_id"],)).fetchone()
            assert not db.execute("SELECT 1 FROM execution_receipts WHERE name='ask_human' AND state='started'").fetchone()
            steps = db.execute("""SELECT json_extract(payload, '$.step') FROM events JOIN scheduled_turns USING(turn_id)
                WHERE session_id=? AND purpose IN ('task.assigned','clarification.resume') AND type='model.started'
                ORDER BY seq""", (owner["session_id"],))
            assert [r[0] for r in steps] == [1, 2, 3, 4, 5, 6]

        client.portal.call(verify)


def test_formal_answer_keeps_its_owner_obligation_across_many_windows(tmp_path):
    class OwnerWithQuestion:
        decisions = 0

        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            if payload.get("work_purpose", payload["delivery"]["purpose"]) == "task.assigned":
                if payload["delivery"]["purpose"] == "task.assigned":
                    return tool("ask_human", "wait", {
                        "source_message_id": payload["task"]["source_message_id"], "text": "使用周一吗？"})
                self.decisions += 1
                if self.decisions <= 12:
                    return tool("list_artifacts", str(self.decisions), {})
                return tool("submit_result", "submit", {**submission(self.version), "task_id": payload["task"]["id"]})
            if payload.get("review_request"):
                return tool("review_result", "review", {**decision(), "task_id": payload["task"]["id"],
                            "submission_id": payload["review_request"]["submission"]["id"]})
            return {"role": "assistant", "content": "Noted"}

    model = OwnerWithQuestion()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, _, owner, _, tokens, _, task, model.version = build(client)
        queue = scheduler(client)
        queue.runtime.max_steps = 2
        run_until_idle(client, queue)
        question, = snapshot(client, base, OPERATOR)["questions"]
        send(client, base, OPERATOR, request_id=key(), text="是", reply_to=question["question_id"])
        run_until_idle(client, queue)
        assert model.decisions == 13
        result = client.get(f"{base}/tasks/{task}", headers=auth(tokens[owner["member_id"]])).json()
        assert result["status"] == "accepted"

        def answer_events():
            return list(queue.db.execute("""SELECT e.type, json_extract(r.action_key,'$[1]') FROM events e
                JOIN scheduled_turns s USING(turn_id) JOIN work_recovery r USING(turn_id)
                WHERE s.purpose='clarification.resume' AND e.type IN ('work.checkpoint','model.step_limit')"""))

        assert [tuple(row) for row in client.portal.call(answer_events)] == [("work.checkpoint", "owner")] * 6


def test_restart_after_approval_request_commit_resumes_only_on_decision(tmp_path, monkeypatch):
    async def idle(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(GitApprovals, "run", idle)
    repo, model = prepare_target(tmp_path), TaskPush()

    def app():
        return create_app(model=model, sandbox=FileSandbox(), state_dir=tmp_path / "state", bootstrap=bootstrap,
                          operator_token=OPERATOR, schedule=False, git_targets_dir=tmp_path / "targets")

    with TestClient(app()) as client:
        base = build(client)[0]
        stopped = stop_during_wait(client, scheduler(client), monkeypatch, "request_push")

    with TestClient(app()) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert not model.results
        approval, = approvals(client, base)
        assert client.portal.call(lambda: queue.db.execute("SELECT status FROM turns WHERE id=?", (stopped,)).fetchone()[0]) == "waiting_approval"
        endpoint = f"/v1/approvals/{approval['approval_id']}/decision"
        result = client.post(endpoint, headers=auth(OPERATOR), json=decision_payload(approval, "reject", "do-not-send"))
        assert result.is_success, result.text
        run_until_idle(client, queue)
        assert len(model.results) == 1 and not approvals(client, base)
        assert read_ref(repo) is None
        assert not client.portal.call(lambda: queue.db.execute(
            "SELECT 1 FROM execution_receipts WHERE turn_id=? AND state='started'", (stopped,)).fetchone())


def test_clarification_before_registration_keeps_the_original_assignment(tmp_path):
    class AskThenRegister:
        calls = 0

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["message"]["kind"] == "assignment":
                return tool("ask_human", "clarify", {
                    "text": "需要网页版吗？", "source_message_id": p["message"]["id"]})
            if p["delivery"]["purpose"] == "clarification.resume":
                self.calls += 1
                if self.calls == 1:
                    raise ModelUnavailable("model decision timed out")
                if self.calls == 2:
                    return tool("register_goal", "register", {
                        "request_id": key(), "source_message_id": p["source_message"]["id"]})
            return {"role": "assistant", "content": "Noted"}

    model = AskThenRegister()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, _, _ = setup_team(client)
        queue = scheduler(client)
        original = send(client, base, OPERATOR, request_id=key(), kind="assignment", text="交付工作台")
        run_until_idle(client, queue)
        question, = snapshot(client, base, OPERATOR)["questions"]
        send(client, base, OPERATOR, request_id=key(), text="需要", reply_to=question["question_id"])
        run_until_idle(client, queue)
        assert model.calls == 1
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        goal, = snapshot(client, base, OPERATOR)["goals"]
        assert goal["source_message_id"] == original["message_id"]
        keys = client.portal.call(lambda: [r[0] for r in queue.db.execute(
            "SELECT action_key FROM work_recovery WHERE source_id=? AND session_id=?",
            (original["message_id"], lead["session_id"]))])
        assert len(keys) == 2 and len(set(keys)) == 1


def test_automatic_failure_budget_is_shared_across_answers(tmp_path):
    class RepeatedTimeout:
        attempts = 0

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            d = p["delivery"]
            if p.get("work_purpose", d["purpose"]) == "task.assigned":
                self.attempts += 1
                if self.attempts == 2:
                    return tool("ask_human", "wait", {
                        "source_message_id": p["task"]["source_message_id"], "text": "要修改格式吗？"})
                raise ModelUnavailable("model decision timed out")
            return {"role": "assistant", "content": "Done"}

    model = RepeatedTimeout()
    with TestClient(service(tmp_path, model, Files())) as client:
        base, _, owner, _, _, _, _, _ = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        due(client, queue)
        run_until_idle(client, queue)
        question, = snapshot(client, base, OPERATOR)["questions"]
        send(client, base, OPERATOR, request_id=key(), text="不用", reply_to=question["question_id"])
        for _ in range(5):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        # Asking a question is a completed model decision. It breaks the failure streak,
        # and the first recovery is still counted in the audit trail.
        assert model.attempts == 5
        history = client.portal.call(lambda: queue.db.execute("""
            SELECT state, attempts, action_key, failure_count, recovery_count
            FROM work_recovery r JOIN work_recovery_budget USING(action_key)
            WHERE r.session_id=? ORDER BY r.rowid
        """, (owner["session_id"],)).fetchall())
        first, resumed = history
        assert first["action_key"] == resumed["action_key"] and first["attempts"] == 1
        assert (resumed["state"], resumed["attempts"]) == ("blocked", 3)
        assert (resumed["failure_count"], resumed["recovery_count"]) == (3, 3)


def test_answered_question_replay_does_not_pause_the_followup(tmp_path):
    class Replay:
        calls = 0
        request = key()

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p.get("work_purpose", p["delivery"]["purpose"]) == "task.assigned":
                self.calls += 1
                if self.calls <= 2:
                    return tool("ask_human", f"ask-{self.calls}", {
                        "request_id": self.request, "source_message_id": p["task"]["source_message_id"],
                        "text": "需要离线运行吗？"})
                return tool("submit_result", "deliver", {**submission(version), "task_id": task})
            return {"role": "assistant", "content": "Done"}

    model = Replay()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, _, owner, _, _, _, task, version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        question, = snapshot(client, base, OPERATOR)["questions"]
        send(client, base, OPERATOR, request_id=key(), text="需要", reply_to=question["question_id"])
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert model.calls == 3
        assert len(snapshot(client, base, OPERATOR)["questions"]) == 1
        assert client.portal.call(lambda: queue.db.execute(
            "SELECT count(*) FROM task_submissions WHERE task_id=?", (task,)).fetchone()[0]) == 1
        assert not client.portal.call(lambda: queue.db.execute(
            "SELECT 1 FROM work_recovery WHERE state='waiting_human' AND session_id=?",
            (owner["session_id"],)).fetchone())


@pytest.mark.parametrize("reference_original", [True, False])
def test_registration_survives_two_business_questions(tmp_path, reference_original):
    class TwoQuestions:
        seen = []

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            d = p["delivery"]
            if len(self.seen) < 3:
                self.seen.append((d["purpose"], (p.get("source_message") or p["message"])["id"],
                                  {t["function"]["name"] for t in tools}))
                if len(self.seen) < 3:
                    source = original["message_id"] if reference_original else p["message"]["id"]
                    return tool("ask_human", f"q-{len(self.seen)}", {
                        "text": ["谁是读者？", "用哪种语言？"][len(self.seen) - 1], "source_message_id": source})
                if "register_goal" in self.seen[-1][2]:
                    return tool("register_goal", "register", {
                        "request_id": key(), "source_message_id": self.seen[-1][1]})
            return {"role": "assistant", "content": "Noted"}

    model = TwoQuestions()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, _, _ = setup_team(client)
        queue = scheduler(client)
        original = send(client, base, OPERATOR, request_id=key(), kind="assignment", text="写一份简报")
        for text in ["工程师", "中文"]:
            run_until_idle(client, queue)
            pending = [q for q in snapshot(client, base, OPERATOR)["questions"] if not q["answer_message_id"]]
            assert len(pending) == 1
            send(client, base, OPERATOR, request_id=key(), text=text, reply_to=pending[0]["question_id"])
        run_until_idle(client, queue)
        assert [x[0] for x in model.seen] == ["message", "clarification.resume", "clarification.resume"]
        assert all(source == original["message_id"] and "register_goal" in tools for _, source, tools in model.seen)
        registered, = snapshot(client, base, OPERATOR)["goals"]
        assert registered["source_message_id"] == original["message_id"]
        records = client.portal.call(lambda: [tuple(r) for r in queue.db.execute("""
            SELECT action_key, step FROM work_recovery JOIN execution_checkpoints USING(turn_id)
            WHERE source_id=? AND session_id=? ORDER BY work_recovery.rowid""",
            (original["message_id"], lead["session_id"]))])
        assert len(records) == 3 and len({r[0] for r in records}) == 1
        assert [r[1] for r in records] == [1, 2, 4]


@pytest.mark.parametrize("operation", ["submit_result", "submit_with_evidence", "review_result"])
def test_restart_after_formal_effect_but_before_tool_completion(tmp_path, monkeypatch, operation):
    class Deliver:
        actions = []

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "task.assigned":
                name = "submit_with_evidence" if operation == "submit_with_evidence" else "submit_result"
                self.actions.append(name)
                args = submission(version)
                if name == "submit_with_evidence":
                    del args["request_id"]
                return tool(name, "send", {"task_id": task, **args})
            if p.get("review_request"):
                self.actions.append("review_result")
                return tool("review_result", "approve", {
                    **decision(), "task_id": task, "submission_id": p["review_request"]["submission"]["id"]})
            return {"role": "assistant", "content": "Noted"}

    model = Deliver()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        interrupted = stop_during_wait(client, scheduler(client), monkeypatch, operation)
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue = scheduler(client)
        for _ in range(2):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)

        def inspect():
            db = queue.db
            assert db.execute("SELECT COUNT(*) FROM task_submissions").fetchone()[0] == 1
            assert db.execute("SELECT COUNT(*) FROM task_reviews").fetchone()[0] == 1
            assert db.execute("SELECT status FROM turns WHERE id=?", (interrupted,)).fetchone()[0] == "completed"
            assert db.execute("SELECT state FROM work_recovery WHERE turn_id=?", (interrupted,)).fetchone()[0] == "finished"
            record = db.execute("""SELECT state, json_extract(result,'$.ok') FROM execution_receipts
                WHERE turn_id=? AND name=?""", (interrupted, operation)).fetchone()
            assert tuple(record) == ("completed", 1)

        client.portal.call(inspect)
        assert len(model.actions) == 2
