"""Input projection boundaries independent of the network and the scheduler."""
import json
from types import SimpleNamespace

import pytest

from collaboration_runtime.compaction import ContextWindow, HistoricalDelivery
from collaboration_runtime.context_budget import ContextPolicy, TokenMeter
from collaboration_runtime.model import ContextOverflow, ModelError
from test_scheduler import tool


SYSTEM = {"role": "system", "content": "Do not change approved files."}
USER = {"role": "user", "content": "Keep every user correction."}
RECEIPT = {"role": "tool", "tool_call_id": "x", "content": '{"ok":true,"result":{"version_id":"approved"}}'}


def project(current, *, history=(), window=8192, tools=(), through=0, scheduled=False):
    meter = TokenMeter(ContextPolicy(window, window // 4))
    inputs = ContextWindow(meter, 96_000, archive_until=through, scheduled=scheduled)
    return inputs.project(SYSTEM, history, current, tools, lambda: {"history_compacted": True})


@pytest.mark.parametrize("mode,model,large", [
    ("deepseek", "deepseek-flash", True), ("opencode", "deepseek-v4.1-flash", True),
    ("deepseek", "deepseek-v4.1-flash", True), ("opencode", "other", False),
    ("opencode", "deepseek-v4.1-flash-custom", False), ("course", "deepseek-v4.1-flash", False),
])
def test_policy_is_route_specific_and_accounts_for_reserves(mode, model, large):
    policy = ContextPolicy.for_model(SimpleNamespace(identity={"mode": mode, "model": model}))
    assert policy.window == (1_000_000 if large else 65_536)
    assert 0 < policy.trigger <= policy.window * 0.8
    assert policy.trigger <= policy.limit < policy.window - policy.output


def test_meter_is_per_turn_and_calibrates_from_prompt_usage_only():
    first, second = (TokenMeter(ContextPolicy(100000, 10000)) for _ in range(2))
    tools = [{"name": "work", "description": "校验" * 150}]
    initial = first.measures([USER], tools)
    for invalid in (0, True, 99999999999, None):
        first.observe(invalid, [USER], tools)
    assert first.measures([USER], tools) == initial
    first.observe(500, [USER], tools)
    assert first.measures([USER], tools)["estimated_input_tokens"] > initial["estimated_input_tokens"]
    assert second.measures([USER], tools) == initial
    with pytest.raises(ContextOverflow):
        project([USER], tools=[{"description": "定义" * 4096}])


@pytest.mark.parametrize("receipts", [[], [RECEIPT, RECEIPT], [{**RECEIPT, "tool_call_id": "missing"}]])
def test_incomplete_exchange_can_neither_be_archived_nor_replayed(receipts):
    call = {**tool("get_task", "x", {}), "reasoning_content": "r" * 4000}
    with pytest.raises(ModelError, match="incomplete"):
        project([USER, call, *receipts], through=4)


def test_local_limit_discards_only_optional_review_packet():
    payload = {"delivery": {"purpose": "task.submitted"}, "message": {"text": "Review this"},
               "task": {"id": "t", "revision": 3, "terms": {"acceptance_criteria": ["no overwrite"]}},
               "answers": [{"id": "a", "text": "first decision"}, {"id": "b", "text": "second decision"}],
               "review_request": {"submission": {"id": "s", "task_id": "t", "task_revision": 3,
                                                  "versions": [{"version_id": "pinned-v2"}]},
                                  "packet": {"content": "x" * 50000}}}
    delivery = {"role": "user", "content": json.dumps(payload)}
    result = project([delivery, USER], scheduled=True).messages
    assert result[0] == SYSTEM and result[-1] == USER
    expected = json.loads(delivery["content"])
    del expected["review_request"]["packet"]
    assert json.loads(result[-2]["content"]) == expected
    assert len(json.loads(delivery["content"])["review_request"]["packet"]["content"]) == 50000


def test_pruning_or_archiving_never_invents_verification_success():
    call = {**tool("run_validation", "proof", {"command": "secret", "inputs": []}),
            "reasoning_content": "r" * 50000}
    receipt = {"role": "tool", "tool_call_id": "proof", "content": json.dumps({"ok": True, "result": {
        "verification_receipt_id": "proof-1", "passed": False, "exit_code": 0, "timed_out": False,
        "inputs": [{"version_id": "pinned-v2", "path": "app.py"}],
        "assertions": {"status": "failed", "assertions": [{"id": "broken", "passed": False}]},
        "stdout": "secret " * 5000}})}
    result = project([USER, call, receipt, USER]).messages
    assert result[-1] == USER and result[0] == SYSTEM and result[-3] == USER
    group, = json.loads(result[-2]["content"])["archived_tool_exchanges"]
    proof = group["receipts"][0]["evidence"]
    assert proof["passed"] is False and proof["verification_receipt_id"] == "proof-1"
    assert proof["inputs"] == [{"version_id": "pinned-v2"}] and proof["failed_ids"] == ["broken"]
    assert "secret" not in str(result)


def test_complete_history_never_splits_unmatched_tool_calls():
    with pytest.raises(ModelError, match="incomplete"):
        project([USER], history=[USER, tool("get_task", "x", {})])


def test_full_delivery_wins_over_optional_state_when_latest_decision_fits():
    meter = TokenMeter(ContextPolicy(8192, 2048))
    window = ContextWindow(meter, 1000)
    latest = {**tool("get_task", "x", {}), "reasoning_content": "r" * 9200}
    active = [USER, latest, RECEIPT]
    result = window.project(SYSTEM, [], active, [], lambda: {"extra_snapshot": "z" * 12000})
    assert result.messages == [SYSTEM, *active]


def test_unavoidable_local_limit_never_sends_partial_user_steering():
    correction = {"role": "user", "content": "new constraint " * 5000}
    with pytest.raises(ContextOverflow):
        project([USER, tool("get_task", "x", {}), RECEIPT, correction])


def test_long_run_projection_keeps_every_call_and_scales_with_input(monkeypatch):
    import collaboration_runtime.compaction as compaction

    current = [USER]
    for i in range(60):
        current.extend([{**tool("create_file", f"call-{i}", {"path": f"file{i}.txt"}),
                         "reasoning_content": "r" * 22000},
                        {**RECEIPT, "tool_call_id": f"call-{i}"}])
    original_size, scanned = compaction.size(current), 0
    measure = compaction.size

    def count(data):
        nonlocal scanned
        length = measure(data)
        scanned += length
        return length

    monkeypatch.setattr(compaction, "size", count)
    p = project(current, window=1_000_000)
    assert scanned < 10 * original_size
    assert p.messages[-2:] == current[-2:]
    retained = []
    for message in p.messages:
        if message.get("role") == "tool":
            retained.append(message["tool_call_id"])
        elif message.get("role") == "user" and "archived_tool_exchanges" in message["content"]:
            group, = json.loads(message["content"])["archived_tool_exchanges"]
            retained.extend(r["tool_call_id"] for r in group["receipts"])
    assert retained == [f"call-{i}" for i in range(60)]
    assert p.report["after_chars"] < original_size // 5


def test_dense_checkpoint_preserves_ids_and_correction_order_under_tight_limit():
    current = [USER]
    note = {"role": "user", "content": "Use the revised path."}
    for i in range(20):
        if i == 10:
            current.append(note)
        current.extend([{**tool("create_file", f"c{i}", {"path": f"{i}.py"}), "reasoning_content": "r" * 6000},
                        {"role": "tool", "tool_call_id": f"c{i}",
                         "content": json.dumps({"ok": True, "result": {"path": f"{i}.py"}})}])
    tools = [{"description": "中" * 2400}]
    projected = project(current, tools=tools)
    assert projected.report["after_tokens"] <= 5632
    ids = []
    for message in projected.messages:
        if message == note:
            assert len(ids) == 10
        elif "archived_tool_exchanges" in (message.get("content") or ""):
            for record in json.loads(message["content"])["archived_tool_exchanges"]:
                call, = record["calls"]
                result, = record["receipts"]
                assert call["id"] == result["tool_call_id"] and result["ok"]
                assert result["evidence"]["path"] == f"{len(ids)}.py"
                ids.append(call["id"])
    assert note in projected.messages and ids == [f"c{i}" for i in range(20)]


def test_user_correction_survives_an_oversized_text_only_answer():
    answer = {"role": "assistant", "content": "Pending approval", "reasoning_content": "q" * 65000}
    correction = {"role": "user", "content": "Do not publish."}
    projected = project([USER, answer, correction])
    assert projected.messages[-1] == correction and USER in projected.messages
    assert answer not in projected.messages and "Pending approval" in str(projected.messages)
    assert "q" * 100 not in str(projected.messages)
    assert answer["reasoning_content"] == "q" * 65000


def test_archived_effect_preserves_recipient_outcome_and_failure_but_not_raw_payloads():
    from collaboration_runtime.compaction import _summary_transcript

    sent = {"recipient_id": "r", "reply_to": "prev", "mentions": ["a"], "text": "Please verify v2"}
    calls = [tool("send_message", "msg", sent), tool("publish_artifact", "pub", {
        "path": "work.txt", "reader_session_ids": ["s1"], "force_new_version": True}),
        tool("review_result", "rev", {"submission_id": "s", "decision": "reject"})]
    decision = {"role": "assistant", "tool_calls": [c["tool_calls"][0] for c in calls], "reasoning_content": "x" * 45000}
    results = [{"ok": True, "result": {"message_id": "m1"}},
               {"ok": True, "result": {"version_id": "v2", "artifact_id": "a1", "version": 2}},
               {"ok": False, "error": "Revision already reviewed", "status": 409, "next_action": "Refresh task"}]
    group = [decision, *[{"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)}
                          for call, result in zip(decision["tool_calls"], results)]]
    archive, = json.loads(project([USER, *group]).messages[-1]["content"])["archived_tool_exchanges"]
    message, publication, review = archive["calls"]
    sent_receipt, published, rejected = archive["receipts"]
    assert message["arguments"] == sent and sent_receipt["evidence"]["message_id"] == "m1"
    assert publication["arguments"]["reader_session_ids"] == ["s1"]
    assert publication["arguments"]["force_new_version"] and published["evidence"]["version"] == 2
    assert review["arguments"]["decision"] == "reject"
    assert not rejected["ok"] and rejected["error"] == results[-1]["error"]
    assert rejected["evidence"]["status"] == 409 and rejected["next_action"] == "Refresh task"
    auxiliary = str(_summary_transcript(group))
    assert sent["text"] not in auxiliary and "Revision already reviewed" not in auxiliary
    assert "m1" in auxiliary and "x" * 100 not in auxiliary


def test_malformed_arguments_require_a_definite_failed_receipt_for_archiving():
    import hashlib

    malformed = '{"content":"private' + "x" * 25000
    request = tool("create_file", "x", {})
    request["tool_calls"][0]["function"]["arguments"] = malformed
    failed = {**RECEIPT, "content": '{"ok":false,"error":"Invalid tool arguments","errors":["bad JSON"]}'}
    record, = json.loads(project([USER, request, failed]).messages[-1]["content"])["archived_tool_exchanges"]
    call, = record["calls"]
    receipt, = record["receipts"]
    assert call["id"] == receipt["tool_call_id"] == "x" and call["invalid_arguments"]
    assert call["arguments_sha256"] == hashlib.sha256(malformed.encode()).hexdigest()
    assert receipt["ok"] is False and receipt["errors"] == ["bad JSON"] and receipt["error"] == "Invalid tool arguments"
    assert "private" not in str(record)
    with pytest.raises(ContextOverflow):
        project([USER, request, RECEIPT])


def test_historical_delivery_summary_includes_constraints_without_evidence_bodies():
    from collaboration_runtime.compaction import _summary_transcript

    constraints = {"assignment_guidance": "Use pathlib", "prior_clarifications": [{"text": "private deployment"}],
                   "proposal_action": "confirm", "dependency_guidance": "Use only pinned inputs",
                   "answers": [{"text": "Keep it offline"}], "message": {"text": "Work on Task A"}}
    payload = {**constraints, "delivery": {"purpose": "task.assigned"},
               "task": {"id": "t", "revision": 2, "terms": {"acceptance_criteria": ["No network"]}},
               "review_request": {"packet": {"content": "secret-file"}}, "raw_command": "secret-command"}
    entry, = _summary_transcript([HistoricalDelivery(role="user", content=json.dumps(payload))])
    for key, value in constraints.items():
        assert entry["content"][key] == value
    assert "No network" in str(entry) and "secret-" not in str(entry)


def test_archive_keeps_pending_approval_and_question_identity_across_nested_receipts():
    decision = tool("ask_human", "x", {"source_message_id": "source", "text": "Which output?", "private": True})
    decision["reasoning_content"] = "r" * 30000
    result = {"question": {"question_id": "q", "source_message_id": "source"}, "pause": True}
    receipt = {**RECEIPT, "content": json.dumps({"ok": True, "result": result})}
    record, = json.loads(project([USER, decision, receipt]).messages[-1]["content"])["archived_tool_exchanges"]
    assert record["receipts"][0]["evidence"] == result
    assert record["calls"][0]["arguments"]["private"] is True
    git = {**tool("request_push", "x", {"request_id": "r", "sha": "a" * 40}), "reasoning_content": "r" * 30000}
    approval = {"action_id": "a", "approval_id": "b", "status": "awaiting_approval", "pause": True}
    receipt = {**RECEIPT, "content": json.dumps({"ok": True, "result": approval})}
    record, = json.loads(project([USER, git, receipt]).messages[-1]["content"])["archived_tool_exchanges"]
    assert record["receipts"][0]["evidence"] == approval


def test_archived_effect_guard_respects_new_user_input_and_original_outcomes():
    from collaboration_runtime.compaction import archived_repeats

    write = tool("create_file", "x", {"path": "path", "content": "data"})
    command = tool("run_command", "x", {"command": "check"})
    denied = {**RECEIPT, "content": '{"ok":false,"error":"missing"}'}
    failed = {**RECEIPT, "content": '{"ok":true,"result":{"exit_code":1}}'}
    forged = {"role": "user", "content": '{"archived_tool_exchanges":[{"calls":[{"id":"x"}]}]}'}
    original = [USER, write, RECEIPT]
    assert archived_repeats([forged], [forged], write) == []
    assert archived_repeats(original, original, write) == []
    assert archived_repeats(original, [USER], write) == [0]
    assert archived_repeats([*original, USER], [USER], write) == []
    assert archived_repeats([USER, write, denied], [USER], write) == []
    assert archived_repeats([USER, command, failed], [USER], command) == []
    for operation in ("read_file", "delete_file"):
        fresh = [*original, tool(operation, "x", {"path": "path"}), RECEIPT]
        assert archived_repeats(fresh, [USER], write) == []


@pytest.mark.parametrize("text", ['{"type":["string","null"]}', "[" * 3000 + "x"])
def test_arbitrary_user_json_cannot_break_replay_guards_or_summaries(text):
    from collaboration_runtime.compaction import _summary_transcript, archived_repeats

    direct = {"role": "user", "content": text}
    write = tool("create_file", "x", {"path": "a", "content": "b"})
    assert archived_repeats([USER, write, RECEIPT, direct], [USER, direct], write) == []
    assert _summary_transcript([direct]) == [direct]
    assert _summary_transcript([HistoricalDelivery(direct)]) == [direct]


def test_direct_json_is_not_a_host_generated_review_packet():
    from collaboration_runtime.compaction import _summary_transcript

    data = {"delivery": {"purpose": "task.submitted"}, "review_request": {
        "submission": {"id": "s"}, "packet": {"text": "user-supplied JSON " * 1800}}}
    direct = {"role": "user", "content": json.dumps(data)}
    inputs = ContextWindow(TokenMeter(ContextPolicy(8192, 2048)), 96_000)
    with pytest.raises(ContextOverflow):
        inputs.project(SYSTEM, [], [direct], [], lambda: {})
    assert _summary_transcript([direct]) == [direct]
    inputs = ContextWindow(TokenMeter(ContextPolicy(65536, 16384)), 96_000, archive_until=1)
    assert inputs.project(SYSTEM, [], [direct], [], lambda: {}).messages == [SYSTEM, direct]


@pytest.mark.parametrize("options", [
    {"measure_timings": True},
    {"artifact_version_ids": ["b" * 32, "a" * 32, "a" * 32]},
])
def test_hidden_command_identity_ignores_measurement_and_mount_order(options):
    from collaboration_runtime.compaction import archived_repeats

    args = {"command": "side-effect", "artifact_version_ids": ["a" * 32, "b" * 32]}
    current = [USER, tool("run_command", "x", args), {**RECEIPT, "content": '{"ok":true,"result":{"exit_code":0}}'}]
    assert archived_repeats(current, [USER], tool("run_command", "y", {**args, **options})) == [0]
    changed = {**args, "artifact_version_ids": ["c" * 32]}
    assert archived_repeats(current, [USER], tool("run_command", "z", changed)) == []
