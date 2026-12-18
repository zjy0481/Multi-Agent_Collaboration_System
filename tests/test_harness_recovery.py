"""Unattended work must survive missing chat prompts, timeouts and restarts."""

import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.model import ModelUnavailable
from test_collaboration import OPERATOR, auth, bootstrap, send, snapshot
from test_delegation import context, key, ok, terms
from test_delivery_priority import run_one, scheduler
from test_scheduler import Sandbox, current_delivery, tool, wait_until
from test_task_results import decision, publish, register, review, submission, submit


def service(path, model, sandbox, *, schedule=False):
    return create_app(model=model, sandbox=sandbox, search=object(), bootstrap=bootstrap,
                      operator_token=OPERATOR, state_dir=path, schedule=schedule)


def run_until_idle(client, queue, limit=30):
    async def drain():
        for _ in range(limit):
            job = queue._claim_one()
            if job is None:
                return
            queue.runtime.launch(*job)
            await queue.runtime.active[job[0]].task
        pytest.fail("scheduler failed to become idle")
    client.portal.call(drain)


def workflow(client, base):
    return ok(client.get(f"{base}/activity", headers=auth(OPERATOR))).get("workflow", {})


def assert_participants_finished(client, owner, reviewer):
    # These fake Leads intentionally omit acceptance. Check the finished owner
    # and reviewer independently of that remaining coordination action.
    runtime = client.app.state.runtime
    assert not client.portal.call(lambda: runtime.db.execute("""
        SELECT 1 FROM work_recovery WHERE session_id IN (?,?) AND state!='finished'
    """, (owner["session_id"], reviewer["session_id"])).fetchone())


def build(client):
    base, lead, others, tokens, goal = context(client)
    owner, reviewer = others[:2]
    task = register(client, base, lead["member_id"], tokens, goal,
                    terms(owner["member_id"], reviewer["member_id"]))
    version = publish(client, base, owner, [lead, reviewer], b"checked")
    return base, lead, owner, reviewer, tokens, goal, task, version


class NoChat:
    """A model that will never do work in a progress or ordinary message."""
    owner_calls = 0
    review_calls = 0

    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        purpose = payload["delivery"]["purpose"]
        if purpose == "task.assigned" and payload["delivery"]["session_id"] == self.owner["session_id"]:
            self.owner_calls += 1
            if self.owner_calls == 1:
                return tool("run_command", "smoke", {"command": "first"})
            if self.owner_calls == 2:
                raise ModelUnavailable("model decision timed out")
            if self.owner_calls == 3:
                assert any(m.get("tool_call_id") == "smoke" for m in messages)
                return tool("submit_result", "deliver", {**submission(self.version), "task_id": self.task})
        if payload.get("review_request"):
            self.review_calls += 1
            if self.review_calls == 1:
                raise ModelUnavailable("model request timed out")
            sub = payload["review_request"]["submission"]
            assert sub["versions"][0]["version_id"] == self.version["version_id"]
            if self.review_calls == 2:
                return tool("review_result", "accept", {**decision(), "task_id": self.task,
                                                        "submission_id": sub["id"]})
        return {"role": "assistant", "content": "Noted"}


def test_owner_and_review_resume_without_nudges_across_restart(tmp_path):
    model, sandbox = NoChat(), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        model.owner, model.version, model.task = owner, version, task
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.owner_calls == 2
        assignment = snapshot(client, base, OPERATOR)["goals"][0]["source_message_id"]
        state = workflow(client, base).get(assignment, {})
        assert state.get("status") == "retrying"
        assert state["next_attempt_at"] and state["records"]
        assert not any("/retry" in m["text"] for m in snapshot(client, base, OPERATOR)["messages"])
        assert not any("操作者续跑" in m["text"] for m in snapshot(client, base, tokens[lead["member_id"]])["messages"])
        assert client.get(f"{base}/activity", headers=auth(tokens[owner["member_id"]])).status_code == 403
        assert client.portal.call(queue._claim_one) is None
    with TestClient(service(tmp_path, model, sandbox, schedule=True)) as client:
        endpoint = f"{base}/tasks/{task}"
        wait_until(lambda: ok(client.get(endpoint, headers=auth(tokens[owner['member_id']])))["status"] == "accepted",
                   timeout=15)
        assert [cmd for _, cmd in sandbox.commands] == ["first"]
        assert model.owner_calls == 3 and model.review_calls == 2
        assert not any("/retry" in m["text"] for m in snapshot(client, base, OPERATOR)["messages"])
        assert_participants_finished(client, owner, reviewer)


def test_obsolete_owner_retry_is_rejected_when_result_is_already_submitted(tmp_path):
    model, sandbox = NoChat(), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        model.owner, model.version, model.task = owner, version, task
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.owner_calls == 2
        turn = client.portal.call(lambda: queue.db.execute(
            "SELECT turn_id FROM scheduled_turns WHERE session_id=? AND purpose='task.assigned'",
            (owner["session_id"],)).fetchone()[0])
        ok(submit(client, f"{base}/tasks/{task}", tokens[owner["member_id"]], submission(version)))
        endpoint = f"/v1/sessions/{owner['session_id']}/turns/{turn}/retry"
        assert client.post(endpoint, headers=auth(OPERATOR)).status_code == 409
        assert [cmd for _, cmd in sandbox.commands] == ["first"]


def due(client, queue, *, sweep=False):
    def call():
        with queue.db:
            queue.db.execute("UPDATE work_recovery SET next_at=0 WHERE state='retrying'")
        if sweep:
            queue.runtime.recovery.next_sweep = 0
    client.portal.call(call)


class TextThenSubmit:
    def __init__(self):
        self.events = []
        self.owners = 0

    async def complete(self, messages, tools):
        p = current_delivery(messages)
        self.events.append((p["delivery"]["purpose"], p["delivery"]["session_id"]))
        if self.events[-1] == ("task.assigned", self.owner["session_id"]):
            self.owners += 1
            if self.owners == 2:
                return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})
        if p.get("review_request"):
            sub = p["review_request"]["submission"]
            return tool("review_result", "accept", {**decision(), "task_id": self.task, "submission_id": sub["id"]})
        return {"role": "assistant", "content": "Done"}


def test_text_is_not_a_delivery_and_registered_proposals_are_quiet(tmp_path):
    model = TextThenSubmit()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, model.owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.owners == 1
        assert any(item['status'] == 'retrying' for item in workflow(client, base).values())
        due(client, queue)
        run_until_idle(client, queue)
        assert model.owners == 2
        assert all(purpose != 'delegation.proposal' for purpose, _ in model.events)
        assert len([ev for ev in model.events if ev[0] == 'task.submitted']) == 1
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(tokens[model.owner['member_id']])))["status"] == "accepted"
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert model.owners == 2


def test_restart_repairs_lost_owner_but_ignores_already_submitted_notice(tmp_path):
    model = TextThenSubmit()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, model.owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        def orphan():
            with queue.db:
                queue.db.execute("UPDATE message_deliveries SET status='completed' WHERE purpose='task.assigned'")
        client.portal.call(orphan)
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.owners == 1
        ok(submit(client, f"{base}/tasks/{model.task}", tokens[model.owner["member_id"]], submission(model.version)))
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert model.owners == 1
        assert_participants_finished(client, model.owner, reviewer)


def test_bounded_recovery_remains_blocked_across_restart(tmp_path):
    class Down:
        calls = 0

        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] == "task.assigned":
                self.calls += 1
                raise ModelUnavailable("request timed out with private information")
            return {"role": "assistant", "content": "Done"}

    model = Down()
    for i in range(2):
        with TestClient(service(tmp_path, model, Sandbox())) as client:
            if i == 0:
                base, *rest = build(client)
            queue = scheduler(client)
            for _ in range(6):
                due(client, queue, sweep=True)
                run_until_idle(client, queue)
            progress = workflow(client, base)
            assert model.calls == 3
            assert "private information" not in json.dumps(progress)
            entry, = progress.values()
            assert entry["status"] == "blocked" and not entry["next_attempt_at"]
            assert client.portal.call(queue._claim_one) is None


def test_pending_owner_notice_cannot_act_after_a_human_submission(tmp_path):
    model = TextThenSubmit()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, model.owner, reviewer, tokens, goal, model.task, model.version = build(client)
        ok(submit(client, f"{base}/tasks/{model.task}", tokens[model.owner["member_id"]], submission(model.version)))
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.owners == 0
        assert len([p for p, s in model.events if p == 'task.submitted']) == 1
        assert all(p != 'delegation.proposal' for p, _ in model.events)


def test_command_from_stale_inflight_model_never_reaches_workspace(tmp_path):
    from collaboration_runtime.task_results import SubmitResultInput

    class Late:
        changed = False

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p['delivery']['purpose'] == 'task.assigned' and not self.changed:
                self.changed = True
                actor = queue.collaboration.auth.member(owner['session_id'])
                queue.collaboration.delegation.results.command(
                    actor.team_id, actor, task, SubmitResultInput.model_validate(submission(version)))
                return tool("run_command", "late-effect", {"command": "late-effect"})
            return {"role": "assistant", "content": "Done"}

    model, sandbox = Late(), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.changed
        assert not sandbox.commands
        assert client.portal.call(lambda: queue.db.execute(
            "SELECT 1 FROM events WHERE type='work.obsolete'").fetchone()) is not None


def test_recovered_owner_is_retired_before_launch_on_revision_change(tmp_path):
    model = TextThenSubmit()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, model.owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        client.portal.call(run_one, queue)  # Lead
        job = client.portal.call(queue._claim_one)
        assert job and job[0] == model.owner['session_id']
        newer = register(client, base, lead["member_id"], tokens, goal,
                         terms(model.owner["member_id"], reviewer["member_id"]),
                         task_id=model.task, base_revision=1)
        assert newer == model.task
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.owners == 0
        assert ('task.updated', model.owner["session_id"]) in model.events
        assert client.portal.call(lambda: queue.db.execute(
            "SELECT status FROM turns WHERE id=?", (job[1],)).fetchone()[0]) == 'completed'


def test_expired_lease_reuses_checkpoint_without_duplicate_claim(tmp_path):
    model = TextThenSubmit()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, model.owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        client.portal.call(run_one, queue)
        job = client.portal.call(queue._claim_one)
        assert job[0] == model.owner['session_id']
        def expire():
            with queue.db:
                queue.db.execute("UPDATE work_recovery SET lease_until=0 WHERE turn_id=?", (job[1],))
            queue.runtime.recovery.next_sweep = 0
        client.portal.call(expire)
        assert client.portal.call(run_one, queue) == job[1]
        assert model.owners == 1
        assert client.portal.call(queue._claim_one) is None
        assert client.portal.call(lambda: queue.runtime.journal.checkpoint(job[1]))['generation'] == 2


def test_activity_preserves_recovery_history_and_marks_the_actual_reviewer(tmp_path):
    model = NoChat()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        model.owner, model.task, model.version = owner, task, version
        queue = scheduler(client)
        run_until_idle(client, queue)
        due(client, queue)
        run_until_idle(client, queue)
        result = ok(client.get(f"{base}/activity", headers=auth(OPERATOR)))
        entry, = result['workflow'].values()
        assert entry['status'] == 'retrying'
        assert entry['role_id'] == reviewer['role_id']
        assert entry['records'][0]['role_id'] == reviewer['role_id']
        assert any(r['kind'] == 'resuming' and r['role_id'] == owner['role_id'] for r in entry['records'])
        roles = {m['role_id']: m['status'] for m in result['members']}
        assert roles[reviewer['role_id']] == 'retrying' and roles[owner['role_id']] == 'idle'
        due(client, queue)
        running = client.portal.call(queue._claim_one)
        assert running[0] == reviewer["session_id"]
        status, = workflow(client, base).values()
        assert status['status'] == 'reviewing', status
        assert status['role_id'] == reviewer['role_id']
        assert len(status['records']) <= 12
        text = json.dumps(status)
        for private in ('/retry', 'turn_id', running[1], reviewer['session_id'], version["version_id"], task):
            assert private not in text


def test_explicit_private_and_group_mentions_wake_the_target_but_plain_updates_do_not(tmp_path):
    class Model:
        seen = []

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            self.seen.append((p['message']['text'], p['delivery']['session_id']))
            return {"role": "assistant", "content": "Done"}

    model = Model()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        dev = others[0]
        send(client, base, OPERATOR, request_id=key(), kind='progress', text='仅供同步', goal_id=goal)
        send(client, base, OPERATOR, request_id=key(), kind='progress', text='请检查新版',
             recipient_id=dev['member_id'], mentions=[dev['member_id']], goal_id=goal)
        send(client, base, tokens[lead['member_id']], request_id=key(), kind='progress',
             text='请排查缺陷', mentions=[dev['member_id']])
        run_until_idle(client, scheduler(client))
        assert ('请检查新版', dev['session_id']) in model.seen
        assert [s for text, s in model.seen if text == '请排查缺陷'] == [dev['session_id']]
        assert not any(text == '仅供同步' for text, _ in model.seen)


@pytest.mark.parametrize("purpose", ["task.assigned", "task.submitted", "task.approved"])
def test_sweep_can_rebuild_a_lost_formal_delivery_from_business_facts(tmp_path, purpose):
    model = TextThenSubmit()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, model.owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        endpoint = f"{base}/tasks/{model.task}"
        if purpose != "task.assigned":
            sub = ok(submit(client, endpoint, tokens[model.owner["member_id"]], submission(model.version)))
            if purpose == "task.approved":
                ok(review(client, endpoint, tokens[reviewer["member_id"]], sub["submission_id"], decision()))

        def lose_delivery():
            with queue.db:
                assert queue.db.execute("DELETE FROM message_deliveries WHERE purpose=?", (purpose,)).rowcount
        client.portal.call(lose_delivery)
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        target = {"task.assigned": model.owner, "task.submitted": reviewer, "task.approved": lead}[purpose]
        assert model.events.count((purpose, target["session_id"])) == 1, model.events
        queue.runtime.recovery.next_sweep = 0
        run_until_idle(client, queue)
        assert model.events.count((purpose, target["session_id"])) == 1


def test_unanswered_acceptance_handoff_is_retried_then_stops_with_a_reason(tmp_path):
    model = TextThenSubmit()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, model.owner, reviewer, tokens, goal, model.task, model.version = build(client)
        endpoint = f"{base}/tasks/{model.task}"
        sub = ok(submit(client, endpoint, tokens[model.owner["member_id"]], submission(model.version)))
        ok(review(client, endpoint, tokens[reviewer["member_id"]], sub["submission_id"], decision()))
        queue = scheduler(client)
        for _ in range(6):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert model.events.count(("task.approved", lead["session_id"])) == 3, model.events
        entry, = workflow(client, base).values()
        assert entry["status"] == "blocked" and not entry["next_attempt_at"]


def test_sweep_adopts_an_unfinished_owner_from_before_recovery_was_enabled(tmp_path):
    model = TextThenSubmit()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, model.owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.owners == 1

        def remove_plan():
            with queue.db:
                queue.db.execute("DELETE FROM work_recovery WHERE session_id=?", (model.owner["session_id"],))
                queue.db.execute("DELETE FROM events WHERE type='work.unfinished'")
        client.portal.call(remove_plan)
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert model.owners == 2, model.events
        assert ok(client.get(f"{base}/tasks/{model.task}",
                             headers=auth(tokens[model.owner["member_id"]])))["status"] == "accepted"


def test_formal_review_skips_later_commands_in_the_same_batch(tmp_path):
    class ReviewAndWrite:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if req := p.get("review_request"):
                sub = req["submission"]
                review_call = tool("review_result", "approve", {
                    **decision(), "task_id": sub["task_id"], "submission_id": sub["id"]})
                write = tool("run_command", "late", {"command": "late"})
                review_call["tool_calls"].extend(write["tool_calls"])
                return review_call
            return {"role": "assistant", "content": "Noted"}

    sandbox = Sandbox()
    with TestClient(service(tmp_path, ReviewAndWrite(), sandbox)) as client:
        base, _, owner, _, tokens, _, task, version = build(client)
        ok(submit(client, f"{base}/tasks/{task}", tokens[owner["member_id"]], submission(version)))
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert client.portal.call(lambda: queue.db.execute("SELECT count(*) FROM task_reviews").fetchone()[0]) == 1
        assert sandbox.commands == []
        assert client.portal.call(lambda: queue.db.execute("""
            SELECT count(*) FROM events WHERE type='tool.skipped' AND json_extract(payload, '$.tool_call_id')='late'
        """).fetchone()[0]) == 1


def test_review_from_a_conversation_also_stops_later_batch_writes(tmp_path):
    class ReviewDuringChat:
        reviewed = False

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p.get("review_request"):
                raise ModelUnavailable("model decision timed out")
            if p["message"]["text"] == "请检查当前提交" and not self.reviewed:
                self.reviewed = True
                response = tool("review_result", "approve", {
                    **decision(), "task_id": task, "submission_id": sub["submission_id"]})
                response["tool_calls"] += tool("run_command", "late", {"command": "late"})["tool_calls"]
                return response
            return {"role": "assistant", "content": "Done"}

    sandbox = Sandbox()
    with TestClient(service(tmp_path, ReviewDuringChat(), sandbox)) as client:
        base, _, owner, reviewer, tokens, _, task, version = build(client)
        sub = ok(submit(client, f"{base}/tasks/{task}", tokens[owner["member_id"]], submission(version)))
        send(client, base, OPERATOR, request_id=key(), text="请检查当前提交", recipient_id=reviewer["member_id"])
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert client.portal.call(lambda: queue.db.execute("SELECT count(*) FROM task_reviews").fetchone()[0]) == 1
        assert sandbox.commands == []
        assert client.portal.call(lambda: queue.db.execute("""
            SELECT COUNT(*) FROM events WHERE type='tool.skipped' AND json_extract(payload,'$.tool_call_id')='late'
        """).fetchone()[0]) == 1


def test_submission_from_a_conversation_stops_later_batch_writes(tmp_path):
    class SendDuringChat:
        sent = False

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["message"]["text"] == "请提交当前成果" and not self.sent:
                self.sent = True
                response = tool("submit_result", "deliver", {**submission(version), "task_id": task})
                response["tool_calls"] += tool("run_command", "late", {"command": "late"})["tool_calls"]
                return response
            return {"role": "assistant", "content": "Done"}

    sandbox = Sandbox()
    with TestClient(service(tmp_path, SendDuringChat(), sandbox)) as client:
        base, _, owner, _, _, _, task, version = build(client)
        send(client, base, OPERATOR, request_id=key(), text="请提交当前成果", recipient_id=owner["member_id"])
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert client.portal.call(lambda: queue.db.execute("SELECT count(*) FROM task_submissions").fetchone()[0]) == 1
        assert sandbox.commands == []
        assert client.portal.call(lambda: queue.db.execute("""
            SELECT COUNT(*) FROM events WHERE type='tool.skipped' AND json_extract(payload,'$.tool_call_id')='late'
        """).fetchone()[0]) == 1


@pytest.mark.parametrize("action", ["submit_result", "review_result"])
def test_formal_action_from_direct_session_skips_the_rest_of_the_batch(tmp_path, action):
    class Direct:
        sent = False

        async def complete(self, messages, tools):
            if self.sent:
                return {"role": "assistant", "content": "Done"}
            self.sent = True
            response = tool(action, "commit", {**arguments, "task_id": task})
            response["tool_calls"] += tool("run_command", "late", {"command": "late"})["tool_calls"]
            return response

    sandbox = Sandbox()
    with TestClient(service(tmp_path, Direct(), sandbox)) as client:
        base, _, owner, reviewer, tokens, _, task, version = build(client)
        member, arguments = owner, submission(version)
        if action == "review_result":
            sub = ok(submit(client, f"{base}/tasks/{task}", tokens[owner["member_id"]], arguments))
            member, arguments = reviewer, {**decision(), "submission_id": sub["submission_id"]}
        result = ok(client.post(f"/v1/sessions/{member['session_id']}/turns",
                                headers=auth(tokens[member["member_id"]]), json={"text": "处理当前任务"}))
        db = client.app.state.runtime.db
        wait_until(lambda: client.portal.call(lambda: db.execute(
            "SELECT status FROM turns WHERE id=?", (result["turn_id"],)).fetchone()[0]) == "completed")
        assert client.portal.call(lambda: db.execute("SELECT count(*) FROM task_submissions").fetchone()[0]) == 1
        assert client.portal.call(lambda: db.execute("SELECT count(*) FROM task_reviews").fetchone()[0]) == (
            1 if action == "review_result" else 0)
        assert sandbox.commands == []
        assert client.portal.call(lambda: db.execute("""
            SELECT COUNT(*) FROM events WHERE turn_id=? AND type='tool.skipped'
            AND json_extract(payload,'$.tool_call_id')='late'
        """, (result["turn_id"],)).fetchone()[0]) == 1


def test_replaying_returned_submission_cannot_finish_new_owner_work(tmp_path):
    class Resubmit:
        calls = 0

        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] == "task.returned":
                self.calls += 1
                if self.calls == 1:
                    return tool("submit_result", "replay", {**original, "task_id": task})
                if self.calls == 2:
                    return tool("submit_result", "resubmit", {**submission(updated), "task_id": task})
            return {"role": "assistant", "content": "Done"}

    model = Resubmit()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, _, task, version = build(client)
        original = submission(version)
        endpoint = f"{base}/tasks/{task}"
        first = ok(submit(client, endpoint, tokens[owner["member_id"]], original))
        ok(review(client, endpoint, tokens[reviewer["member_id"]], first["submission_id"], decision("returned")))
        updated = publish(client, base, owner, [lead, reviewer], b"checked again")
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.calls == 2
        assert client.portal.call(lambda: queue.db.execute("SELECT count(*) FROM task_submissions").fetchone()[0]) == 2
        assert not client.portal.call(lambda: queue.db.execute("""
            SELECT 1 FROM events e JOIN scheduled_turns s USING(turn_id)
            WHERE s.purpose='task.returned' AND e.type IN ('model.retry_requested', 'work.unfinished')
        """).fetchone())


def test_consecutive_provider_failures_shrink_the_next_input_without_reexecuting_tools(tmp_path):
    from collaboration_runtime.context_window import size

    class Verbose(Sandbox):
        def run(self, workspace_id, command, **kwargs):
            result = super().run(workspace_id, command, **kwargs)
            return {**result, "stdout": command + "-" + "x" * 20000}

    class Slow:
        inputs = []
        calls = 0

        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] != "task.assigned":
                return {"role": "assistant", "content": "Noted"}
            self.calls += 1
            if self.calls <= 3:
                return tool("run_command", str(self.calls), {"command": f"check-{self.calls}"})
            self.inputs.append(list(messages))
            if self.calls <= 5:
                raise ModelUnavailable("model request timed out")
            return tool("submit_result", "submit", {**submission(version), "task_id": task})

    model, sandbox = Slow(), Verbose()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        *_, task, version = build(client)
        queue = scheduler(client)
        for _ in range(3):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        original, first, last = model.inputs
        assert size(original) > 48000 and size(first) > 48000
        assert size(last) <= 48000
        assert current_delivery(last)["task"]["id"] == task
        assert last[-1]["tool_call_id"] == "3" and "check-3" in last[-1]["content"]
        assert [command for _, command in sandbox.commands] == ["check-1", "check-2", "check-3"]
        assert client.portal.call(lambda: queue.db.execute("""
            SELECT COUNT(*) FROM execution_receipts
            WHERE name='run_command' AND state='completed' AND length(result)>20000
        """).fetchone()[0]) == 3
        assert client.portal.call(lambda: queue.db.execute("SELECT count(*) FROM task_submissions").fetchone()[0]) == 1
        assert client.portal.call(lambda: queue.db.execute("""
            SELECT COUNT(*) FROM events WHERE type='model.context_compacted'
            AND json_extract(payload,'$.reason')='consecutive_failures'
        """).fetchone()[0]) == 1
