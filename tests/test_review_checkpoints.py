"""Review decisions run through the real scheduler and execution journal."""
import json

import pytest
from fastapi.testclient import TestClient

from test_collaboration import OPERATOR, auth, send, snapshot
from test_delegation import context, ok, terms
from test_delivery_priority import run_one, scheduler
from test_harness_replay import LinesSandbox
from test_harness_recovery import run_until_idle, service
from test_progress_budget import Windows, setup
from test_scheduler import current_delivery, tool
from test_task_results import decision, publish, register, submission, submit
from test_work_handoffs import rows
from test_workspace import MemorySandbox


class Reviewer(Windows):
    def __init__(self):
        super().__init__("list")
        self.checks = []
        self.lead = []

    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        names = {t["function"]["name"] for t in tools}
        if payload["delivery"]["purpose"] == "task.replan":
            self.lead.append(payload["blocker"])
            return tool("resume_work", "focus", {"next_step": "Check the pinned result and decide."})
        if payload.get("review_request"):
            self.checks.append((payload, names))
            action = self.check(len(self.checks), payload, names)
            if action:
                return action
        else:
            assert "record_review_progress" not in names
            if payload["delivery"]["purpose"] == "task.assigned":
                return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})
        return await super().complete(messages, tools)

    def check(self, n, payload, names):
        if n in (21, 41):
            return progress(n)
        if n < 43:
            return tool("list_artifacts", str(n), {})


def progress(n, **changes):
    return tool("record_review_progress", str(n), {
        "updates": [{"criterion": 1, "status": "pending", "evidence": f"Observed sample {n}"}],
        "next_criterion": 1, "next_check": "Check the missing edge case", **changes,
    })


def test_checkpoint_preserves_findings_and_limits_tools_only_until_a_focused_check(tmp_path):
    model, sandbox = Reviewer(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=20)
        queue.runtime.context_chars = 4096
        run_until_idle(client, queue)
        assert len(model.checks) == 43
        for n in (21, 41):
            payload, names = model.checks[n - 1]
            assert names == {"review_result", "record_review_progress", "get_task"}
            assert payload["review_state"]["checkpoint"]
            resumed, tools = model.checks[n]
            assert "run_validation" in tools and "run_command" in tools
            assert resumed["review_state"]["findings"][0]["evidence"] == f"Observed sample {n}"
        assert model.checks[40][0]["review_state"]["findings"][0]["evidence"] == "Observed sample 21"
        assert not model.lead
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"
        assert len(rows(client, queue, "SELECT * FROM task_reviews")) == 1


@pytest.mark.parametrize("note_first", [False, True])
def test_mixed_progress_batch_rejects_note_without_aborting_review(tmp_path, note_first):
    class Mixed(Reviewer):
        def check(self, n, payload, names):
            if n == 1:
                return tool("list_artifacts", "inspect", {})
            if n == 2:
                assert payload["review_state"]["checkpoint"]
                first, second = tool("get_task", "task", {"task_id": self.task}), progress(n)
                if note_first:
                    first, second = second, first
                first["tool_calls"] += second["tool_calls"]
                return first
            if n == 3:
                assert payload["review_state"]["checkpoint"]
                return progress(n)

    model, sandbox = Mixed(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=1)
        run_until_idle(client, queue)
        receipts = rows(client, queue, """SELECT name, result FROM execution_receipts
            WHERE name IN ('record_review_progress', 'get_task') ORDER BY step, position""")
        assert len(receipts) == 3
        task = next(r for r in receipts if r["name"] == "get_task")
        assert json.loads(task["result"])["ok"]
        rejected, accepted = [json.loads(r["result"]) for r in receipts if r["name"] == "record_review_progress"]
        assert not rejected["ok"] and "alone" in rejected["error"]
        assert accepted["ok"]
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"


def test_no6_uninterrupted_tool_calls_must_yield_to_lead_then_resume(tmp_path):
    class Loop(Reviewer):
        def check(self, n, payload, names):
            if not self.lead and n < 65:
                # Ignore the narrower tool list, like an old or misbehaving model.
                return tool("run_command", str(n), {"command": f"read {n}"})
            if self.lead:
                assert "run_command" in names

    model, sandbox = Loop(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        assert len(model.lead) == 1
        assert model.lead[0]["cause"] == "review.blocked"
        assert model.lead[0]["review"]["reason"] == "decision_required"
        assert len(sandbox.runs) == 20
        assert len(model.checks) <= 25
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"


def test_blocked_review_shares_only_criterion_and_reason_and_keeps_notes(tmp_path):
    class Blocked(Reviewer):
        def check(self, n, payload, names):
            if n == 1:
                return progress(n, next_check=None, blocker="environment")
            if n == 2:
                self.after = payload

    model, sandbox = Blocked(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        assert len(model.lead) == 1
        assert model.lead[0]["review"] == {"reason": "environment", "criterion": 1}
        assert "Observed sample" not in json.dumps(model.lead)
        assert model.after["review_state"]["findings"][0]["evidence"] == "Observed sample 1"
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"


def test_repeated_requests_to_recheck_one_item_cannot_renew_forever(tmp_path):
    class Repeat(Reviewer):
        def check(self, n, payload, names):
            if not self.lead and n < 80:
                if "list_artifacts" in names:
                    return tool("list_artifacts", str(n), {})
                return progress(n)

    model, sandbox = Repeat(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        assert len(model.lead) == 1
        assert 60 < len(model.checks) < 70
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"


def test_draft_validates_criterion_and_does_not_leak_into_formal_decision(tmp_path):
    class Corrections(Reviewer):
        def check(self, n, payload, names):
            if n == 1:
                return progress(n)
            if n == 2:
                return progress(n, updates=[{"criterion": 2, "status": "met", "evidence": "Wrong item"}])
            if n == 3:
                return progress(n, updates=[{"criterion": 1, "status": "met", "evidence": "ambiguous"}] * 2)

    model, sandbox = Corrections(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        notes = rows(client, queue, """SELECT json_extract(result,'$.ok') AS ok FROM execution_receipts
            WHERE name='record_review_progress' ORDER BY step""")
        assert [r["ok"] for r in notes] == [1, 0, 0]
        assert model.checks[3][0]["review_state"]["findings"][0]["evidence"] == "Observed sample 1"
        assert "Observed sample" not in rows(client, queue, "SELECT data FROM task_reviews")[0]["data"]
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"


def test_restart_preserves_the_checkpoint_and_actual_failure_after_archiving(tmp_path):
    class ReviewFailure(Reviewer):
        def check(self, n, payload, names):
            if n == 1:
                return tool("run_validation", "failed-check", {
                    "inputs": [{"version_id": self.version["version_id"]}],
                    "command": "check-two-lines", "assertion_ids": ["two-lines"]})
            if n == 2:
                return progress(n)
            if n <= 4:
                return tool("list_artifacts", str(n), {})

    model, sandbox = ReviewFailure(), LinesSandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=4)
        for _ in range(20):
            client.portal.call(run_one, queue)
            if len(model.checks) >= 4:
                break
        assert len(model.checks) == 4
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        queue.runtime.max_steps = 4
        queue.runtime.context_chars = 2048
        run_until_idle(client, queue)
        state = model.checks[4][0]["review_state"]
        assert state["checkpoint"] and state["focus"]["next_criterion"] == 1
        assert state["last_validation_failure"]["failed_ids"] == ["two-lines"]
        assert state["last_validation_failure"]["receipt_id"].endswith(":1:0")
        assert len(rows(client, queue, "SELECT * FROM execution_receipts WHERE name='run_validation'")) == 1
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"


def test_answer_keeps_findings_and_resolved_criterion_clears_focus(tmp_path):
    class Clarification(Reviewer):
        def check(self, n, payload, names):
            if n == 1:
                return progress(n)
            if n == 2:
                return tool("ask_human", "question", {"request_id": "qa-question",
                            "source_message_id": payload["task"]["source_message_id"], "text": "Which fixture?"})
            if n == 3:
                return tool("record_review_progress", "resolved", {"updates": [
                    {"criterion": 1, "status": "met", "evidence": "Confirmed after clarification"}]})

    model, sandbox = Clarification(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        question, = snapshot(client, base, OPERATOR)["questions"]
        send(client, base, OPERATOR, request_id="qa-answer", text="Use the published fixture.",
             reply_to=question["question_id"])
        run_until_idle(client, queue)
        resumed = model.checks[2][0]["review_state"]
        assert resumed["findings"][0]["evidence"] == "Observed sample 1"
        assert resumed["focus"]["next_check"] == "Check the missing edge case"
        assert model.checks[3][0]["review_state"]["focus"] is None
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"


def test_expected_nonzero_exit_does_not_overwrite_real_failure():
    from collaboration_runtime.review_window import _failure

    assert _failure({"ok": True, "result": {"passed": True, "exit_code": 1}}) is None


def test_seven_criteria_return_then_new_submission_starts_clean(tmp_path):
    class Seven:
        decisions = []

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if not p.get("review_request"):
                return {"role": "assistant", "content": "Noted"}
            state = p["review_state"]
            self.decisions.append(state)
            n = len(self.decisions)
            if n in (1, 2):
                return tool("record_review_progress", f"note-{n}", {"updates": [
                    {"criterion": i, "status": "met", "evidence": f"Check {i}"}
                    for i in range(3 * n - 2, 3 * n + 1)]})
            sub = p["review_request"]["submission"]
            result = decision("returned" if n <= 4 else "approved")
            result["findings"] = [{"criterion": i, "met": i != 7 or n > 4, "evidence": f"Evidence {i}"}
                                   for i in range(1, 7 if n == 3 else 8)]
            return tool("review_result", f"decision-{n}", dict(result, task_id=sub["task_id"], submission_id=sub["id"]))

    model = Seven()
    with TestClient(service(tmp_path, model, MemorySandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        task = register(client, base, lead["member_id"], tokens, goal,
                        terms(owner["member_id"], reviewer["member_id"],
                              acceptance_criteria=[f"check {i}" for i in range(1, 8)]))
        queue = scheduler(client)
        queue.runtime.max_steps = 2
        endpoint = f"{base}/tasks/{task}"
        old = publish(client, base, owner, [reviewer], b"first")
        ok(submit(client, endpoint, tokens[owner["member_id"]], submission(old)))
        run_until_idle(client, queue)
        assert model.decisions[2]["checkpoint"] and model.decisions[2]["unrecorded"] == [7]
        assert len(model.decisions[3]["findings"]) == 6
        assert rows(client, queue, "SELECT json_extract(result,'$.ok') AS ok FROM execution_receipts "
                    "WHERE name='review_result' ORDER BY step") == [{"ok": 0}, {"ok": 1}]
        new = publish(client, base, owner, [reviewer], b"second", artifact_id=old["artifact_id"])
        ok(submit(client, endpoint, tokens[owner["member_id"]], submission(new)))
        run_until_idle(client, queue)
        assert model.decisions[4]["findings"] == [] and not model.decisions[4]["checkpoint"]
        assert ok(client.get(endpoint, headers=auth(tokens[owner["member_id"]])))["status"] == "accepted"


def test_question_inside_focused_window_keeps_remaining_checks_and_recheck_budget(tmp_path):
    class Focused(Reviewer):
        def check(self, n, payload, names):
            if n in (5, 9):
                return progress(n)
            if n == 10:
                return tool("ask_human", "clarify", {"request_id": "qa-focus",
                            "source_message_id": payload["task"]["source_message_id"], "text": "Which sample?"})
            if n < 10:
                return tool("list_artifacts", str(n), {})

    model, sandbox = Focused(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=4)
        run_until_idle(client, queue)
        question, = snapshot(client, base, OPERATOR)["questions"]
        send(client, base, OPERATOR, request_id="qa-focus-answer", text="Use the second sample.",
             reply_to=question["question_id"])
        run_until_idle(client, queue)
        resumed, names = model.checks[10]
        assert not resumed["review_state"]["checkpoint"] and "run_validation" in names
        assert resumed["review_state"]["already_rechecked"] == [1]
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"
