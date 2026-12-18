"""Exercise recovery and early-drafting guidance through real scheduled turns."""
import json
from threading import Event

from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.model import ModelUnavailable
from collaboration_runtime.search import SearchResults
from test_collaboration import OPERATOR, app as collaboration_app, auth, bootstrap, snapshot
from test_delegation import action, confirm_all, context, create, ok, terms
from test_scheduler import Sandbox, application, current_delivery, tool, turns, wait_until
from test_task_results import decision, publish, register, submission, submit


def test_formal_failure_reports_safe_status_and_retries_saved_tool(tmp_path):
    class Model:
        recovered = False
        notified = Event()

        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            delivery = payload["delivery"]
            if delivery["purpose"] == "task.model_unavailable":
                assert "saved checkpoint" in payload["platform_guidance"]["recovery"]
                self.notified.set()
            if delivery["purpose"] == "task.assigned" and delivery["session_id"] == owner["session_id"]:
                if messages[-1]["role"] == "user":
                    return tool("run_command", "smoke", {"command": "first"})
                assert json.loads(messages[-1]["content"])["result"]["stdout"] == "value-from-first"
                if not self.recovered:
                    raise ModelUnavailable("model decision timed out")
            return {"role": "assistant", "content": "Done"}

    model, sandbox = Model(), Sandbox()
    with TestClient(application(tmp_path, model, sandbox)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        register(client, base, lead["member_id"], tokens, goal, terms(owner["member_id"], reviewer["member_id"]))
        failure = wait_until(lambda: next((t for t in turns(client, owner["session_id"], tokens[owner["member_id"]])
                                          if t["status"] == "failed"), None))
        assert not model.notified.is_set()
        endpoint = f"/v1/sessions/{owner['session_id']}/turns/{failure['turn_id']}/retry"
        operator = [message for message in snapshot(client, base, OPERATOR)["messages"] if endpoint in message["text"]]
        assert operator == []
        state = ok(client.get(f"{base}/activity", headers=auth(OPERATOR)))["workflow"]
        assert any(item["status"] == "retrying" for item in state.values())
        assert failure["turn_id"] not in json.dumps(state)
        assert not any("平台执行通知" in message["text"]
                       for message in snapshot(client, base, tokens[reviewer["member_id"]])["messages"])
        model.recovered = True
        assert client.post(endpoint, headers=auth(OPERATOR)).status_code == 202
        wait_until(lambda: any(t["status"] == "completed" and t["turn_id"] == failure["turn_id"]
                               for t in turns(client, owner["session_id"], tokens[owner["member_id"]])))
        assert [command for _, command in sandbox.commands] == ["first"]


def test_review_failure_reopens_the_same_frozen_submission(tmp_path):
    class Model:
        recovered = False

        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            if payload["delivery"]["purpose"] == "task.submitted" and messages[-1]["role"] == "user":
                if not self.recovered:
                    raise ModelUnavailable("model decision timed out")
                review = payload["review_request"]["submission"]
                assert review["id"] == submitted["submission_id"]
                assert review["versions"][0]["version_id"] == version["version_id"]
                return tool("review_result", "review", {**decision(), "task_id": task_id,
                                                       "submission_id": review["id"]})
            return {"role": "assistant", "content": "Done"}

    model = Model()
    with TestClient(application(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        owner_id, reviewer_id = owner["member_id"], reviewer["member_id"]
        task_id = register(client, base, lead["member_id"], tokens, goal, terms(owner_id, reviewer_id))
        version = publish(client, base, owner, [lead, reviewer], b"evidence")
        submitted = ok(submit(client, f"{base}/tasks/{task_id}", tokens[owner_id], submission(version)))
        failure = wait_until(lambda: next((t for t in turns(client, reviewer["session_id"], tokens[reviewer_id])
                                          if t["status"] == "failed"), None))
        endpoint = f"/v1/sessions/{reviewer['session_id']}/turns/{failure['turn_id']}/retry"
        assert not any(endpoint in m["text"] for m in snapshot(client, base, OPERATOR)["messages"])
        state = ok(client.get(f"{base}/activity", headers=auth(OPERATOR)))["workflow"]
        assert any(item["status"] == "retrying" for item in state.values())
        model.recovered = True
        assert client.post(endpoint, headers=auth(OPERATOR)).status_code == 202
        status_url = f"{base}/tasks/{task_id}"
        wait_until(lambda: ok(client.get(status_url, headers=auth(tokens[reviewer_id])))["status"] == "accepted")


def test_compacted_context_keeps_only_visible_open_proposal_ids(tmp_path):
    service = collaboration_app(tmp_path)
    with TestClient(service) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, outsider = others[:3]
        lead_id = lead["member_id"]
        proposal = create(client, base, tokens[lead_id], goal, terms(owner["member_id"], reviewer["member_id"]))
        proposal_id = proposal["proposal_id"]
        confirm_all(client, proposal_id, {lead_id: tokens[lead_id], **tokens})

        def state(member):
            return client.portal.call(service.state.runtime._context_state, base.rsplit("/", 1)[-1],
                                      member["session_id"], goal, set())

        item, = state(lead)["open_proposals"]
        assert (item["id"], item["version"], item["pending_member_ids"]) == (proposal_id, 1, [])
        assert proposal_id not in str(state(outsider))
        ok(action(client, proposal_id, tokens[lead_id], "assign"))
        assert "open_proposals" not in state(lead)


def test_research_hint_is_one_time_and_never_blocks_search(tmp_path):
    class Search:
        async def search(self, query, limit):
            return SearchResults([{"url": "https://public.example/research", "title": query, "snippet": "Evidence"}],
                                 provider="fixture")

    class Model:
        checked = Event()

        async def complete(self, messages, tools):
            delivery = current_delivery(messages)["delivery"]
            if delivery["purpose"] == "task.assigned" and delivery["session_id"] == owner["session_id"]:
                if messages[-1]["role"] == "user":
                    return {"role": "assistant", "content": None, "tool_calls": [
                        tool("search_web", f"search-{number}", {"query": f"question {number}"})["tool_calls"][0]
                        for number in range(7)
                    ]}
                receipts = [json.loads(item["content"]) for item in messages if item["role"] == "tool"]
                assert len(receipts) == 7 and all(item["ok"] for item in receipts)
                assert [index for index, item in enumerate(receipts) if "draft_checkpoint" in item] == [5]
                self.checked.set()
            return {"role": "assistant", "content": "Done"}

    model = Model()
    app = create_app(model=model, sandbox=Sandbox(), bootstrap=bootstrap, state_dir=tmp_path,
                     search=Search(), operator_token=OPERATOR)
    with TestClient(app) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        register(client, base, lead["member_id"], tokens, goal, terms(owner["member_id"], reviewer["member_id"]))
        assert model.checked.wait(8)
        timed = client.portal.call(lambda: app.state.runtime.db.execute("""
            SELECT count(*) FROM events WHERE type='tool.completed' AND json_extract(payload,'$.name')='search_web'
            AND json_extract(payload,'$.duration_ms')>=0
        """).fetchone()[0])
        assert timed == 7
