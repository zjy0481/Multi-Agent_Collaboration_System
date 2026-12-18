"""Promote explicit group requests and keep business waits separate from recovery."""
import json
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from test_clarifications import ask
from test_collaboration import OPERATOR, app, auth, send, setup_team, snapshot
from test_delegation import key, ok
from test_delivery_priority import scheduler
from test_evaluation_reports import report
from test_goal_lifecycle import terminate
from test_harness_recovery import build, due, service, run_until_idle, workflow
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import decision, submission


def promote(client, base, source, token=OPERATOR):
    return client.post(f"{base}/messages/{source['message_id']}/promote", headers=auth(token))


def activity(client, base):
    return ok(client.get(f"{base}/activity", headers=auth(OPERATOR)))


def test_explicit_promotion_after_chat_clarification_is_idempotent_and_keeps_both_clocks(tmp_path):
    class Lead:
        assignments = []
        duplicate_wakes = []

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["message"]["kind"] == "assignment" and messages[-1]["role"] == "user":
                self.assignments.append(p)
                return tool("register_goal", "register", {"source_message_id": p["message"]["id"], "request_id": key()})
            if p['delivery']['purpose'] in ('clarification.resume', 'clarification.correction'):
                self.duplicate_wakes.append(p)
            return {"role": "assistant", "content": "Noted"}

    model = Lead()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        source = send(client, base, OPERATOR, request_id=key(), text="请帮我做一个预约网页")
        question = ask(client, lead, key(), source["message_id"], "场地数量？")["question"]
        assert promote(client, base, source).status_code == 409
        answer = send(client, base, OPERATOR, request_id=key(), reply_to=question["question_id"], text="三间")
        send(client, base, OPERATOR, request_id=key(), reply_to=answer["message_id"], text="改为四间")
        assert activity(client, base)["promotable"] == [source["message_id"]]
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: promote(client, base, source), range(3)))
        assert all(r.status_code == 200 for r in results)
        new = results[0].json()
        assert all(r.json() == new for r in results)
        assert activity(client, base)["promotions"] == {source["message_id"]: new["message_id"]}
        assert source["message_id"] not in activity(client, base).get('promotable', [])
        run_until_idle(client, scheduler(client))
        assert len(model.assignments) == 1 and not model.duplicate_wakes
        p = model.assignments[0]
        assert p["message"]["text"] == "请帮我做一个预约网页"
        assert p["promoted_from"] == source["message_id"]
        assert [m["text"] for m in p["prior_clarifications"]] == ["场地数量？", "三间", "改为四间"]
        goal, = snapshot(client, base, OPERATOR)["goals"]
        assert goal["source_message_id"] == new["message_id"]
        ok(terminate(client, base, OPERATOR, goal["id"], 1, "cancelled"))
        facts = report(client, goal["id"], OPERATOR)
        assert len(facts["human_waits"]) == 1
        assert facts["requested_at"] < facts["assigned_at"]
        assert facts["request_elapsed_seconds"] > facts["elapsed_seconds"]
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        assert ok(promote(client, base, source)) == new
        assert len(snapshot(client, base, OPERATOR)["goals"]) == 1


def test_promotion_is_operator_only_and_does_not_open_private_context(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens = setup_team(client)
        lead_token = tokens[lead["member_id"]]
        source = send(client, base, OPERATOR, request_id=key(), text="Group request")
        forbidden = [
            send(client, base, lead_token, request_id=key(), text="Agent note"),
            send(client, base, OPERATOR, request_id=key(), text="Private", recipient_id=lead["member_id"]),
            send(client, base, OPERATOR, request_id=key(), text="Reply", reply_to=source["message_id"]),
            send(client, base, OPERATOR, request_id=key(), text="Task", kind="assignment"),
        ]
        assert promote(client, base, source, lead_token).status_code == 403
        assert all(promote(client, base, item).status_code == 409 for item in forbidden)
        assert activity(client, base)["promotable"] == [source["message_id"]]
        chat = client.app.state.collaboration
        result = client.portal.call(chat.execute_tool, lead['session_id'], 'ask_human', json.dumps(
            {'request_id': key(), 'source_message_id': source['message_id'], 'text': 'Private details?', 'private': True}))
        assert result['ok']
        answer = send(client, base, OPERATOR, request_id=key(), text="SECRET ANSWER",
                      reply_to=result["result"]["question"]["question_id"])
        new = ok(promote(client, base, source))
        assert "SECRET ANSWER" not in json.dumps(snapshot(client, base, tokens[others[0]["member_id"]]))
        assert "SECRET ANSWER" not in json.dumps(activity(client, base))
        assert promote(client, base, answer).status_code == 409
        assert len([m for m in snapshot(client, base, OPERATOR)["messages"] if m["id"] == new["message_id"]]) == 1


def test_formal_owner_can_wait_for_private_answer_and_resume_exact_task_once(tmp_path):
    class Question:
        wakes = []
        answers = []

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            purpose = p["delivery"]["purpose"]
            if purpose == 'task.assigned' and messages[-1]['role'] == 'user':
                self.wakes.append(purpose)
                return tool("ask_human", "need-scope", {"source_message_id": p["task"]["source_message_id"],
                                                       "text": "会议室需要多少间？"})
            if purpose == 'clarification.resume':
                self.wakes.append(purpose)
                self.answers.append(p)
                if p.get('task', {}).get('id') == task:
                    return tool("submit_result", "finish", {**submission(version), "task_id": task})
            if p.get("review_request"):
                sub = p["review_request"]["submission"]
                return tool("review_result", "review", {**decision(), "task_id": task, "submission_id": sub["id"]})
            return {"role": "assistant", "content": "Done"}

    model, sandbox = Question(), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        questions = [m for m in snapshot(client, base, OPERATOR)["messages"] if m["kind"] == "question"]
        assert len(questions) == 1
        assert questions[0]["recipient_id"] is not None
        assert "会议室" not in json.dumps(snapshot(client, base, tokens[reviewer["member_id"]]), ensure_ascii=False)
        assert next(iter(workflow(client, base).values()))["status"] == "waiting_human"
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.wakes == ["task.assigned"]
        send(client, base, OPERATOR, request_id=key(), text="四间", reply_to=questions[0]["id"])
        run_until_idle(client, queue)
        assert model.wakes == ["task.assigned", "clarification.resume"]
        assert model.answers[0]["answers"][-1]["text"] == "四间"
        assert model.answers[0]["task"]["id"] == task
        assert ok(client.get(f"{base}/tasks/{task}", headers=auth(tokens[owner['member_id']])))["status"] == 'accepted'
        assert not any(e['status'] == "waiting_human" for e in workflow(client, base).values())


def test_lost_answer_receipt_is_read_only_and_bound_to_actor_request_and_body(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, _, tokens = setup_team(client)
        source = send(client, base, OPERATOR, request_id=key(), text="整理文稿")
        q = ask(client, lead, key(), source["message_id"], "字数？")["question"]
        answer = {"request_id": key(), "reply_to": q["question_id"], "text": "两百字"}
        endpoint = f"{base}/messages/receipt"

        def lookup(token=OPERATOR, **changes):
            return client.post(endpoint, headers=auth(token), json={**answer, **changes})

        before = snapshot(client, base, OPERATOR)
        assert ok(lookup()) == {"message_id": None}
        assert snapshot(client, base, OPERATOR) == before
        sent = send(client, base, OPERATOR, **answer)
        after = snapshot(client, base, OPERATOR)
        assert ok(lookup()) == {"message_id": sent["message_id"]}
        assert ok(lookup(tokens[lead["member_id"]])) == {"message_id": None}
        assert ok(lookup(request_id=key())) == {"message_id": None}
        assert lookup(text="一千字").status_code == 409
        assert lookup(reply_to=None).status_code == 409
        assert snapshot(client, base, OPERATOR) == after
        assert sum(m["text"] == "两百字" for m in after["messages"]) == 1
