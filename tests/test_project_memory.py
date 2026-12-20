"""Explicit project lessons are shared only with authorized team members."""
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime import api
from collaboration_runtime.decision_scope import scope_tools
from collaboration_runtime.runtime import DELIVERY_PROMPT
from collaboration_runtime.scheduler import _delivery_guidance
from test_collaboration import app, auth, send
from test_delegation import context, terms
from test_delivery_priority import run_one, scheduler
from test_experience import key, publish, record, second_goal
from test_harness_qa_proof import approve, publish_path
from test_harness_recovery import run_until_idle, service
from test_progress_budget import Windows, setup
from test_scheduler import current_delivery, tool
from test_task_results import register, submission
from test_workspace import MemorySandbox


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(api, "read_llm_config", lambda: {})
    monkeypatch.setattr(api.SearchClient, "from_env", lambda: None)


def call(client, actor, name, **args):
    return client.portal.call(client.app.state.experience_tools.execute,
                              actor["session_id"], name, json.dumps(args))


def snapshot(client, actor, goal, task):
    return client.portal.call(client.app.state.experience.project_memory,
                              actor["session_id"], goal, task)


def test_project_lesson_reports_lengths_without_echoing_content(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, _, members, _, goal = context(client)
        dev = members[0]
        proof = publish(client, base.rsplit("/", 1)[-1], dev, [dev], b"test")
        valid = record(goal, proof)
        for title, text in ((123, 891), (84, 474)):
            args = dict(valid, title="题" * title, text="文" * text)
            result = call(client, dev, "publish_project_lesson", **args)
            assert result["status"] == 422 and not result["ok"]
            assert result["errors"] == [
                {"path": [field], "code": "string_too_long", "max_length": limit, "actual_length": size}
                for field, size, limit in (("title", title, 100), ("text", text, 450)) if size > limit]
            assert "文" not in str(result) and "题" not in str(result)
            assert "retry" in result["next_action"]
        result = call(client, dev, "publish_project_lesson", **dict(valid, sources=valid["sources"] * 4))
        assert result["errors"] == [
            {"path": ["sources"], "code": "too_long", "max_items": 3, "actual_items": 4}]
        result = call(client, dev, "publish_project_lesson", **dict(valid, text="password=do-not-return"))
        assert result["status"] == 422 and "do-not-return" not in str(result)
        assert "credentials" in result["next_action"]
        assert call(client, dev, "publish_project_lesson", **dict(valid, text="文" * 450))["ok"]


def test_project_sharing_is_explicit_scoped_and_rechecked(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        team = base.rsplit("/", 1)[-1]
        dev, qa, outsider = others[:3]
        proof = publish(client, team, dev, [dev, qa], b"versioned test")
        body = record(goal, proof)
        private = call(client, dev, "record_lesson", **body)["result"]
        assert snapshot(client, qa, goal, "booking") == []
        assert snapshot(client, dev, goal, "booking") == []
        shared = call(client, dev, "publish_project_lesson", **body)
        assert shared["ok"] and shared["result"]["lesson_id"] != private["lesson_id"]
        assert call(client, dev, "publish_project_lesson", **body) == shared
        assert not call(client, dev, "publish_project_lesson", **dict(body, title="changed"))["ok"]
        lesson = shared["result"]["lesson_id"]
        assert not snapshot(client, outsider, goal, "booking")
        assert not call(client, outsider, "read_lesson", lesson_id=lesson, target_goal_id=goal)["ok"]
        assert not snapshot(client, qa, goal, "currency conversion")
        later = second_goal(client, base, lead, tokens[lead["member_id"]])
    with TestClient(app(tmp_path)) as client:
        items = snapshot(client, qa, later, "booking cancellation")
        assert [i["id"] for i in items] == [lesson]
        assert all(items[0][k] == body[k] for k in ("text", "applies_when", "invalid_when", "sources"))
        assert items[0]["goal_id"] == goal
        found = call(client, qa, "retrieve_lessons", request_id=key(), target_goal_id=later, query="booking")
        assert [r["access"] for r in found["result"]["lessons"]] == ["project"]
        assert call(client, qa, "read_lesson", lesson_id=lesson, target_goal_id=later)["ok"]

        def revoke():
            db = client.app.state.runtime.db
            with db:
                db.execute("UPDATE artifact_versions SET reader_session_ids=? WHERE version_id=?",
                           (json.dumps([dev["session_id"]]), proof["version_id"]))

        client.portal.call(revoke)
        assert not snapshot(client, qa, later, "booking")
        assert not call(client, qa, "read_lesson", lesson_id=lesson, target_goal_id=later)["ok"]


def test_project_memory_is_bounded_and_rejects_bad_sources_and_credentials(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        dev, qa, outsider = others[:3]
        proof = publish(client, base.rsplit("/", 1)[-1], dev, [dev, qa], b"test")
        body = record(goal, proof)
        for field in ({"text": "token=do-not-publish"}, {"text": "x " * 800}, {"sources": []},
                      {"sources": [{"kind": "artifact", "source_id": key()}]}):
            assert not call(client, dev, "publish_project_lesson", **dict(body, **field))["ok"]
        assert not call(client, outsider, "publish_project_lesson", **body)["ok"]
        private = send(client, base, tokens[dev["member_id"]], request_id=key(), kind="progress",
                       text="Private example", recipient_id=qa["member_id"], mentions=[qa["member_id"]])
        assert not call(client, dev, "publish_project_lesson", **dict(
            body, sources=[{"kind": "message", "source_id": private["message_id"]}]))["ok"]
        for i in range(5):
            payload = dict(body, request_id=key(), title=f"浏览器验证 {i}")
            assert call(client, dev, "publish_project_lesson", **payload)["ok"]
        assert [r["title"] for r in snapshot(client, qa, goal, "执行浏览器验收")] == [
            "浏览器验证 4", "浏览器验证 3", "浏览器验证 2"]
        tools = client.portal.call(client.app.state.experience_tools.tools_for, qa["session_id"])
        for purpose, private in [("message", True), ("message", False), ("task.assigned", False)]:
            selected = scope_tools(tools, purpose=purpose, kind="chat", private=private)
            assert ("publish_project_lesson" in {t["function"]["name"] for t in selected}) == (purpose == "task.assigned")


def test_replan_and_system_agree_on_verification_tasks():
    payload = {"delivery": {"purpose": "task.replan"}, "task": {"terms": {"verification": "tests"}}}
    guidance = _delivery_guidance(payload)["replan"]
    assert "submit_with_evidence" in guidance and "verification_receipt_ids" in guidance
    assert "submit_result" not in guidance
    assert "submit_with_evidence" in DELIVERY_PROMPT
    assert "call submit_result before optional checks" not in DELIVERY_PROMPT


def test_lesson_in_submission_batch_reaches_reviewer_without_extra_step(tmp_path):
    class Model(Windows):
        seen = None

        async def complete(self, messages, tools):
            data = current_delivery(messages)
            if data["delivery"]["purpose"] == "task.assigned":
                self.calls += 1
                # The reviewer's task text has no overlapping topic. Match the pinned version.
                note = dict(record(data["goal_id"], self.version), title="Browser CSP")
                decision = tool("publish_project_lesson", "note", note)
                decision["tool_calls"] += tool("submit_result", "send", dict(
                    submission(self.version), task_id=self.task))["tool_calls"]
                return decision
            if data.get("review_request"):
                self.seen = data.get("project_memory")
            return await super().complete(messages, tools)

    model, sandbox = Model("list"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=2)
        run_until_idle(client, queue)
        assert model.calls == 1
        assert model.seen and model.seen[0]["title"] == "Browser CSP"
        assert client.get(f"{base}/tasks/{model.task}", headers=auth(token)).json()["status"] == "accepted"
        assert not client.portal.call(lambda: queue.db.execute(
            "SELECT 1 FROM execution_checkpoints WHERE history LIKE '%project_memory%'").fetchone())


def test_qa_receives_relevant_upstream_lesson_only_if_every_source_is_readable(tmp_path):
    class Capture:
        first = None

        async def complete(self, messages, tools):
            data = current_delivery(messages)
            if self.first is None and data.get("current_work", {}).get("task_id") == task:
                self.first = data
            return {"role": "assistant", "content": "Done"}

    model, sandbox = Capture(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, others, tokens, goal = context(client)
        dev, qa, reviewer = others[:3]
        lid, did, qid, rid = (m["member_id"] for m in (lead, dev, qa, reviewer))
        upstream = register(client, base, lid, tokens, goal, terms(did, rid, output_grants={qid: ["app.py"]}))
        source = publish_path(client, base, dev, [qa, reviewer], "app.py", b"pinned")
        hidden = publish_path(client, base, dev, [reviewer], "internal.py", b"restricted")
        approve(client, base, tokens, upstream, dev, reviewer, source, additional=[hidden])
        note = dict(record(goal, source), title="Playwright CSP",
                    text="Use a locator to wait for the visible booking card.")
        lesson = call(client, dev, "publish_project_lesson", **note)["result"]
        also_private = [*note["sources"], {"kind": "artifact", "source_id": hidden["version_id"]}]
        assert call(client, dev, "publish_project_lesson", **dict(
            note, title="Restricted implementation", request_id=key(), sources=also_private))["ok"]
        task = register(client, base, lid, tokens, goal, terms(qid, rid, dependency_ids=[upstream],
                                                              verification="tests"))
        queue = scheduler(client)
        for _ in range(20):
            client.portal.call(run_one, queue)
            if model.first:
                break
        assert [x["id"] for x in model.first["project_memory"]] == [lesson["lesson_id"]]
        assert "Restricted implementation" not in json.dumps(model.first)
        assert hidden["version_id"] not in json.dumps(model.first["project_memory"])
        assert "test_receipts" not in model.first["current_work"]
