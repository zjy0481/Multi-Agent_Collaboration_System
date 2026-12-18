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


def test_retry_summarizes_whole_oversized_exchange_with_traceable_evidence():
    from collaboration_runtime.context_window import fit_delivery, size
    system = {"role": "system", "content": "keep instructions"}
    first = {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.assigned"}})}
    decision = {**tool("read_artifact", "call", {"path": "src/a.py", "version_id": "v1"}), "reasoning_content": "r" * 34827}
    receipt = {"role": "tool", "tool_call_id": "call", "content": json.dumps({"ok": True, "result": {"version_id": "v1", "path": "src/a.py", "content": "code"}})}
    current = [first, decision, receipt]
    result, budget = fit_delivery(system, [], current, 48000, {"history_compacted": True}, refocus=True, trimmed=True)
    assert budget == 24000 and size(result) < size([system, *current])
    assert result[0] == system and first in result
    assert decision not in result and receipt not in result
    summary = next(json.loads(m["content"]) for m in result if m["role"] == "user" and 'archived_tool_exchanges' in m["content"])
    exchange = summary["archived_tool_exchanges"][0]
    assert exchange["calls"][0]["id"] == "call"
    assert exchange["calls"][0]["arguments"] == {"path": "src/a.py", "version_id": "v1"}
    assert exchange["receipts"][0]["tool_call_id"] == "call"
    assert exchange["receipts"][0]["evidence"]["version_id"] == "v1"
    assert decision["reasoning_content"] == "r" * 34827 and receipt in current

def test_refocus_preserves_reasoning_and_receipts_for_fitting_exchange():
    from collaboration_runtime.context_window import fit_delivery
    system = {"role": "system", "content": "s"}
    delivery = {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.assigned"}})}
    call = {**tool("get_task", "id", {"task_id": "t"}), "reasoning_content": "full reasoning"}
    receipt = {"role": "tool", "tool_call_id": "id", "content": '{"ok":true,"result":{"id":"t"}}'}
    result, _ = fit_delivery(system, [], [delivery, call, receipt], 8000, {"history_compacted": True}, refocus=True, trimmed=True)
    assert call in result and receipt in result


def test_refocus_reports_actual_sizes_and_fallback_without_content():
    from collaboration_runtime.context_window import fit_delivery_report, size
    system = {"role": "system", "content": "secret system"}
    delivery = {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.assigned"}})}
    steering = {"role": "user", "content": "private " * 120}
    tools = [{"function": {"name": "ask_human"}}]
    result, budget, report = fit_delivery_report(system, [], [delivery, steering], 1800, {"history_compacted": True}, refocus=True, trimmed=False, tools=tools)
    assert report['before_chars'] == size([system, delivery, steering])
    assert report['after_chars'] == size(result)
    assert report['tool_chars'] == size(tools)
    assert report['fallback'] is (budget == 1800)
    assert report['reduced'] is (size(result) < report['before_chars'])
    assert 'secret' not in repr(report) and 'private' not in repr(report)


def test_refocus_keeps_or_summarizes_each_current_exchange_when_combined_size_exceeds_budget():
    from collaboration_runtime.context_window import fit_delivery
    system = {"role": "system", "content": "instructions"}
    first = {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.assigned"}})}
    calls = []
    for i in range(3):
        calls.extend([{**tool("get_task", str(i), {"task_id": f"t{i}"}), "reasoning_content": "r" * 1900},
                      {"role": "tool", "tool_call_id": str(i), "content": json.dumps({"ok": True, "result": {"id": f"t{i}"}})}])
    result, budget = fit_delivery(system, [], [first, *calls], 10000, {"history_compacted": True}, refocus=True, trimmed=True)
    assert budget == 5000
    for i in range(3):
        assert any(m.get("tool_call_id") == str(i) for m in result) or any(
            m.get("role") == "user" and 'archived_tool_exchanges' in m.get("content", "")
            and any(x['id'] == str(i) for exchange in json.loads(m['content'])['archived_tool_exchanges'] for x in exchange['calls'])
            for m in result)


def test_refocus_retains_traceable_prior_receipts_when_history_exceeds_budget():
    from collaboration_runtime.context_window import fit_delivery
    system = {"role": "system", "content": "instructions"}
    history = []
    for i in range(3):
        history += [{"role": "user", "content": f"old {i}"},
                    {**tool("get_task", f"old{i}", {"task_id": f"task{i}"}), "reasoning_content": "r" * 1900},
                    {"role": "tool", "tool_call_id": f"old{i}", "content": json.dumps({"ok": True, "result": {"id": f"task{i}"}})}]
    first = {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.assigned"}})}
    result, budget = fit_delivery(system, history, [first], 10000, {"history_compacted": True}, refocus=True, trimmed=True)
    assert budget == 5000
    for i in range(3):
        assert any(m.get("tool_call_id") == f"old{i}" for m in result) or any(
            m.get("role") == "user" and 'archived_tool_exchanges' in m.get("content", "")
            and any(c['id'] == f"old{i}" for exchange in json.loads(m['content'])['archived_tool_exchanges'] for c in exchange['calls'])
            for m in result)


def test_archive_keeps_business_outcome_and_evidence_identifiers():
    from collaboration_runtime.context_window import fit_delivery
    first = {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.assigned"}})}
    call = {**tool("run_validation", "validation", {"path": "tests/test_a.py"}), "reasoning_content": "r" * 9000}
    receipt = {"role": "tool", "tool_call_id": "validation", "content": json.dumps({"ok": True, "result": {
        "verification_receipt_id": "proof-1", "execution_status": "failed", "passed": False,
        "revision": 3, "assertions": {"total": 5, "failed": 1}, "stdout": "x" * 10000}})}
    result, budget = fit_delivery({"role": "system", "content": "s"}, [], [first, call, receipt], 10000, {}, refocus=True, trimmed=True)
    summary = next(json.loads(m['content'])['archived_tool_exchanges'][0] for m in result if m['role'] == 'user' and 'archived_tool_exchanges' in m['content'])
    evidence = summary['receipts'][0]['evidence']
    assert budget == 5000 and evidence['verification_receipt_id'] == 'proof-1'
    assert evidence['execution_status'] == 'failed' and evidence['passed'] is False
    assert evidence['revision'] == 3 and evidence['assertions']['failed'] == 1
    assert 'stdout' not in evidence


def test_refocus_does_not_drop_unsummarizable_prior_receipt_during_fallback():
    import pytest
    from collaboration_runtime.context_window import fit_delivery
    from collaboration_runtime.model import ModelError
    first = {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.assigned"}})}
    old = {**tool("get_task", "old", {}), "reasoning_content": "r" * 6000}
    old_receipt = {"role": "tool", "tool_call_id": "old", "content": "unstructured output"}
    latest = tool("get_task", "new", {})
    latest_receipt = {"role": "tool", "tool_call_id": "new", "content": "ok"}
    with pytest.raises(ModelError):
        fit_delivery({"role": "system", "content": "s"}, [], [first, old, old_receipt, latest, latest_receipt], 5000, {}, refocus=True, trimmed=True)


def test_summary_excludes_unbounded_arguments_and_arrays():
    from collaboration_runtime.context_window import fit_delivery, size
    first = {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.assigned"}})}
    args = {"path": "src/a.py", "version_id": "v1", "command": "secret " * 6000, "items": ["secret"] * 1000}
    call = {**tool("run_command", "c", args), "reasoning_content": "r" * 4000}
    receipt = {"role": "tool", "tool_call_id": "c", "content": json.dumps({"ok": True, "result": {"id": "proof", "details": ["secret"] * 1000}})}
    result, budget = fit_delivery({"role": "system", "content": "s"}, [], [first, call, receipt], 10000, {}, refocus=True, trimmed=True)
    assert budget == 5000 and size(result) < 5000
    summary = next(json.loads(m['content'])['archived_tool_exchanges'][0] for m in result if m['role'] == 'user' and 'archived_tool_exchanges' in m['content'])
    assert summary['calls'][0]['arguments'] == {"path": "src/a.py", "version_id": "v1"}
    assert summary['receipts'][0]['evidence']['id'] == 'proof'
    assert 'secret' not in json.dumps(summary)


def test_large_latest_group_is_not_archived_when_it_fits():
    from collaboration_runtime.context_window import fit_delivery
    first = {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.assigned"}})}
    decision = {**tool("get_task", "latest", {"task_id": "t"}), "reasoning_content": "r" * 3000}
    receipt = {"role": "tool", "tool_call_id": "latest", "content": '{"ok":true,"result":{"id":"t"}}'}
    result, budget = fit_delivery({"role": "system", "content": "s"}, [], [first, decision, receipt], 10000, {}, refocus=True, trimmed=True)
    assert budget == 5000 and result[-2:] == [decision, receipt]


def test_small_prior_exchange_does_not_prevent_archiving_large_latest_exchange():
    from collaboration_runtime.context_window import fit_delivery, size
    first = {"role": "user", "content": "start"}
    old = tool("get_task", "old", {})
    old_receipt = {"role": "tool", "tool_call_id": "old", "content": '{"ok":true}'}
    latest = {**tool("read_artifact", "new", {}), "reasoning_content": "r" * 7000}
    receipt = {"role": "tool", "tool_call_id": "new", "content": '{"ok":true,"result":{"version_id":"v1"}}'}
    result, budget = fit_delivery(
        {"role": "system", "content": "s"}, [], [first, old, old_receipt, latest, receipt],
        10000, {}, refocus=True, trimmed=False,
    )
    assert budget == 5000 and size(result) < budget
    assert result[1:4] == [first, old, old_receipt]
    exchange, = json.loads(result[-1]["content"])["archived_tool_exchanges"]
    assert exchange["receipts"][0]["evidence"] == {"version_id": "v1"}
