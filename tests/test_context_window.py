"""Model input bounds and persistent, authorized evidence."""
import json

from fastapi.testclient import TestClient

from collaboration_runtime.context_window import bounded_messages, size
from test_collaboration import OPERATOR, app, send
from test_delegation import context, key, ok, terms
from test_task_results import decision, publish, register, review, submission, submit
from test_delivery_priority import run_one, scheduler
from test_scheduler import tool


def test_history_budget_preserves_delivery_and_audit(tmp_path):
    captured = []

    class Model:
        async def complete(self, messages, tools):
            captured.append(messages)
            return {"role": "assistant", "content": "x" * 15000}

    with TestClient(app(tmp_path)) as client:
        base, lead, _, _, goal = context(client)
        queue = scheduler(client)
        queue.runtime.model = Model()
        queue.runtime.context_chars = 32000
        client.portal.call(run_one, queue)
        for i in range(4):
            send(client, base, OPERATOR, request_id=key(), text=f"current decision {i}", goal_id=goal,
                 mentions=[lead["member_id"]])
            client.portal.call(run_one, queue)
        final = captured[-1]
        assert len(json.dumps(final, ensure_ascii=False)) <= 32000
        assert "current decision 3" in str(final) and goal in str(final)
        assert client.portal.call(lambda: queue.db.execute("SELECT COUNT(*) FROM turns WHERE length(history)>15000").fetchone()[0]) == 5


def test_compacted_state_discloses_only_authorized_approval(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, qid = (member["member_id"] for member in (lead, owner, reviewer))
        task = register(client, base, lid, tokens, goal, terms(oid, qid))
        artifact = publish(client, base, owner, [reviewer], b"private evidence")
        endpoint = f"{base}/tasks/{task}"
        sent = ok(submit(client, endpoint, tokens[oid], submission(artifact)))
        approved = ok(review(client, endpoint, tokens[qid], sent["submission_id"], decision()))
        runtime = client.app.state.runtime

        def compact(member):
            return client.portal.call(runtime._context_state, base.rsplit("/", 1)[-1], member["session_id"], goal, set())

        authorized = compact(reviewer)["tasks"][0]
        assert authorized["approved_versions"] == [artifact["version_id"]]
        assert authorized["submission_id"] == sent["submission_id"] and authorized["review_id"] == approved["review_id"]
        masked = compact(lead)
        assert artifact["version_id"] not in str(masked) and sent["submission_id"] not in str(masked)


def test_latest_tool_group_survives_large_output_and_arguments():
    system = {"role": "system", "content": "instructions"}
    delivery = {"role": "user", "content": "current task"}
    steering = {"role": "user", "content": "use the approved edition"}
    decision = tool("get_task", "lookup", {"task_id": "x" * 8000})
    receipt = {"role": "tool", "tool_call_id": "lookup", "content": "ok " * 15000}
    messages = bounded_messages(system, [], [delivery, decision, receipt, steering], 2400, {"goal_id": "g"})
    assert size(messages) <= 2400 and messages[-1] == steering and delivery in messages
    assert messages[-3]["tool_calls"][0]["id"] == messages[-2]["tool_call_id"] == "lookup"
    assert "omitted_chars" in messages[-2]["content"]
    assert len(receipt["content"]) == 45000


def test_compaction_preserves_exact_pending_review_versions():
    submission = {"id": "submission", "task_id": "task", "task_revision": 2,
                  "versions": [{"version_id": "fixed-first"}, {"version_id": "fixed-second"}]}
    packet = {"criteria": [{"number": 1, "requirement": "check it"}],
              "versions": [{"version_id": "fixed-first"}],
              "previous_return": {"recheck_items": ["check date"],
                                  "version_changes": [{"previous_version_id": "old", "current_version_id": "fixed-first"}]}}
    delivery = {"role": "user", "content": json.dumps({
        "message": {"text": "Please review"},
        "delivery": {"purpose": "task.submitted"},
        "review_request": {"submission": {**submission, "evidence": ["x" * 3000]}, "packet": packet},
    })}
    messages = bounded_messages({"role": "system", "content": "instructions"}, [], [delivery], 2400,
                                {"goal_id": "goal"})
    assert len(messages) == 3 and size(messages) <= 2400
    assert json.loads(messages[-1]["content"])["review_request"]["submission"] == submission
    assert json.loads(messages[-1]["content"])["review_request"]["packet"] == packet


def test_large_optional_review_packet_cannot_block_existing_review_turn():
    submission = {"id": "submission", "task_id": "task", "task_revision": 2,
                  "versions": [{"version_id": "fixed"}]}
    delivery = {"role": "user", "content": json.dumps({
        "message": {"text": "Review the submitted version"}, "delivery": {"purpose": "task.submitted"},
        "review_request": {"submission": submission, "packet": {"criteria": ["x" * 4000]}},
    })}
    messages = bounded_messages({"role": "system", "content": "instructions"}, [], [delivery], 2400,
                                {"goal_id": "goal"})
    request = json.loads(messages[-1]["content"])["review_request"]
    assert size(messages) <= 2400 and request == {"submission": submission}


def test_older_artifact_exchange_keeps_precise_excerpt_and_all_receipts():
    system = {"role": "system", "content": "review"}
    first = {"role": "user", "content": "delivery"}
    original = "alpha" * 3000
    decision = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "artifact", "type": "function", "function": {"name": "read_artifact", "arguments": '{"version_id":"v2","start_char":200}'}},
        {"id": "other", "type": "function", "function": {"name": "get_task", "arguments": "{}"}},
    ]}
    result = {"ok": True, "result": {"version_id": "v2", "source_path": "reports/a.md", "path": "/inputs/v2/artifact",
              "text_range": {"start_char": 200, "end_char": 15200, "total_chars": 17000}, "content": original}}
    artifact = {"role": "tool", "tool_call_id": "artifact", "content": json.dumps(result)}
    other = {"role": "tool", "tool_call_id": "other", "content": '{"ok":true}'}
    latest = tool("get_task", "latest", {"task_id": "x"})
    latest_receipt = {"role": "tool", "tool_call_id": "latest", "content": "ok"}
    current = [first, decision, artifact, other, latest, latest_receipt]
    messages = bounded_messages(system, [], current, 3500, {"goal_id": "g"})
    assert size(messages) <= 3500
    assert [m.get("tool_call_id") for m in messages if m["role"] == "tool"] == ["artifact", "other", "latest"]
    compact = json.loads(next(m["content"] for m in messages if m.get("tool_call_id") == "artifact"))["result"]
    assert compact["version_id"] == "v2" and compact["source_path"] == "reports/a.md"
    assert compact["text_range"] == result["result"]["text_range"]
    assert compact["excerpt"] == original[:600]
    assert compact["excerpt_range"] == {"start_char": 200, "end_char": 800}
    assert compact["omitted_chars"] == len(original) - 600 and "content" not in compact
    assert json.loads(artifact["content"]) == result


def test_artifact_compaction_preserves_full_read_and_does_not_include_failed_output():
    decision = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "ok", "type": "function", "function": {"name": "read_artifact", "arguments": '{"version_id":"v1"}'}},
        {"id": "denied", "type": "function", "function": {"name": "read_artifact", "arguments": '{"version_id":"private"}'}},
    ]}
    body = "evidence" * 2000
    good = {"role": "tool", "tool_call_id": "ok", "content": json.dumps({"ok": True, "result": {"version_id": "v1", "content": body}})}
    denied = {"role": "tool", "tool_call_id": "denied", "content": '{"ok":false,"error":"not found"}'}
    latest = tool("get_task", "latest", {})
    messages = bounded_messages({"role": "system", "content": "s"}, [],
        [{"role": "user", "content": "u"}, decision, good, denied, latest,
         {"role": "tool", "tool_call_id": "latest", "content": "ok"}], 3000, {"g": 1})
    result = json.loads(next(m["content"] for m in messages if m.get("tool_call_id") == "ok"))["result"]
    assert result["text_range"] == {"start_char": 0, "end_char": len(body), "total_chars": len(body)}
    assert next(m for m in messages if m.get("tool_call_id") == "denied") == denied
    assert size(messages) <= 3000


def test_artifact_group_is_omitted_atomically_if_excerpt_does_not_fit():
    calls = [{"id": str(i), "type": "function", "function": {"name": "read_artifact", "arguments": "{}"}}
             for i in range(4)]
    decision = {"role": "assistant", "content": None, "tool_calls": calls}
    receipts = [{"role": "tool", "tool_call_id": str(i), "content": json.dumps({"ok": True, "result": {
        "version_id": str(i), "content": "z" * 5000}})} for i in range(4)]
    latest = tool("get_task", "latest", {})
    messages = bounded_messages({"role": "system", "content": "s"}, [],
        [{"role": "user", "content": "u"}, decision, *receipts, latest,
         {"role": "tool", "tool_call_id": "latest", "content": "ok"}], 1600, {"g": 1})
    assert decision not in messages
    assert [m.get("tool_call_id") for m in messages if m["role"] == "tool"] == ["latest"]
    assert size(messages) <= 1600


def test_only_identical_older_artifact_bodies_are_collapsed_without_altering_the_audit():
    from collaboration_runtime.context_window import collapse_repeated_reads
    content = "exact content " * 250
    batch = [{"role": "user", "content": "work"}]
    for i, version in enumerate(("v1", "v2", "v1")):
        batch.extend([tool("read_artifact", str(i), {"version_id": version}),
                      {"role": "tool", "tool_call_id": str(i), "content": json.dumps(
                          {"ok": True, "result": {"version_id": version, "content": content}})}])
    reduced = collapse_repeated_reads(batch)
    assert len(reduced) == len(batch) and content in batch[2]["content"]
    assert content not in reduced[2]["content"] and "v1" in reduced[2]["content"]
    assert reduced[4] == batch[4] and reduced[-1] == batch[-1]
    assert [m.get("tool_call_id") for m in reduced] == [m.get("tool_call_id") for m in batch]


def test_retry_budget_cannot_discard_required_steering_or_overflow_the_original_limit():
    import pytest
    from collaboration_runtime.context_window import fit_delivery
    from collaboration_runtime.model import ModelError

    system = {"role": "system", "content": "keep instructions"}
    delivery = {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.assigned"}})}
    steering = {"role": "user", "content": "new requirement " * 60}
    current = [delivery, steering]
    state = {"history_compacted": True}
    result, budget = fit_delivery(system, [], current, 1600, state, refocus=True, trimmed=False)
    assert result == [system, delivery, steering] and budget == 1600
    result, budget = fit_delivery(system, [], current, 1600, state, refocus=True, trimmed=True)
    assert steering in result and json.loads(result[1]["content"]) == state and budget == 1600
    with pytest.raises(ModelError):
        fit_delivery(system, [], current, 750, state, refocus=True, trimmed=False)
