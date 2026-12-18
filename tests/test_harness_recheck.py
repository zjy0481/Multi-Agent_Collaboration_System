"""An upstream edit needs a current, version-bound decision even if its notice is lost."""

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import ModelUnavailable
from test_delegation import context, key, ok, terms
from test_delivery_priority import scheduler
from test_harness_recovery import due, run_until_idle, service
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import decision, publish, register, review, submission, submit
from test_collaboration import OPERATOR, auth, send, snapshot


class Recheck:
    calls = 0

    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        if payload.get("work_purpose", payload["delivery"]["purpose"]) == "task.needs_recheck":
            self.calls += 1
            if self.calls == 1:
                raise ModelUnavailable("model decision timed out")
            action = payload.get("recheck", {})
            self.last = action
            if self.clarify and self.calls == 2:
                return tool("ask_human", "clarify", {
                    "text": "需要沿用原始格式吗？", "source_message_id": payload["task"]["source_message_id"]})
            if action.get("action") == "return_submission":
                return tool("review_result", "return", {**decision("returned"), "task_id": payload["task"]["id"],
                                                        "submission_id": action["submission_id"]})
        return {"role": "assistant", "content": "Noted"}


@pytest.mark.parametrize("clarify", [False, True])
def test_recheck_after_changed_inputs_reaches_current_reviewer_and_recovers(tmp_path, clarify):
    model = Recheck()
    model.clarify = clarify
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = [m["member_id"] for m in (lead, owner, reviewer)]
        up = register(client, base, lid, tokens, goal, terms(oid, rid))
        version = publish(client, base, owner, [lead, reviewer], b"input")
        sent = ok(submit(client, f"{base}/tasks/{up}", tokens[oid], submission(version)))
        ok(review(client, f"{base}/tasks/{up}", tokens[rid], sent["submission_id"], decision()))
        task = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[up]))
        output = publish(client, base, owner, [lead, reviewer], b"candidate")
        endpoint = f"{base}/tasks/{task}"
        sub = ok(submit(client, endpoint, tokens[oid], submission(output)))
        register(client, base, lid, tokens, goal, terms(oid, rid, deliverables=["next"]),
                 task_id=up, base_revision=1)

        queue = scheduler(client)
        def lose():
            with queue.db:
                assert queue.db.execute("""DELETE FROM message_deliveries
                    WHERE purpose='task.needs_recheck' AND session_id=? AND status='pending'""",
                    (reviewer["session_id"],)).rowcount == 1
        client.portal.call(lose)
        for _ in range(3):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert model.calls == 2
        if clarify:
            question, = snapshot(client, base, OPERATOR)["questions"]
            send(client, base, OPERATOR, request_id=key(), text="沿用", reply_to=question["question_id"])
            run_until_idle(client, queue)
            assert model.calls == 3
            keys = client.portal.call(lambda: [row[0] for row in queue.db.execute(
                "SELECT action_key FROM work_recovery WHERE session_id=? AND json_extract(action_key,'$[1]')='recheck'",
                (reviewer["session_id"],))])
            assert len(keys) == 2 and len(set(keys)) == 1
        assert model.last["submission_id"] == sub["submission_id"]
        current = ok(client.get(endpoint, headers=auth(tokens[rid])))
        assert current["result"]["submissions"][-1]["review"]["decision"] == "returned"
        assert client.portal.call(lambda: queue.db.execute("""
            SELECT COUNT(*) FROM task_reviews WHERE submission_id=?
        """, (sub["submission_id"],)).fetchone()[0]) == 1
