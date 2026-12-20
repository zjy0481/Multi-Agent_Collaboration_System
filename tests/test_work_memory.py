"""Current work survives compaction without widening the model or evidence boundary."""
import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.compaction import ContextWindow
from collaboration_runtime.context_budget import ContextPolicy, TokenMeter
from collaboration_runtime.journal import ExecutionJournal
from collaboration_runtime.work_memory import NOTE, WorkMemory
from test_collaboration import OPERATOR, send, snapshot
from test_delivery_priority import scheduler
from test_harness_recovery import run_until_idle, service
from test_progress_budget import Windows, setup
from test_scheduler import current_delivery, tool
from test_task_results import submission
from test_work_handoffs import rows
from test_workspace import MemorySandbox


def test_work_target_is_optional_and_bounded_by_route():
    model = SimpleNamespace(identity={"mode": "opencode", "model": "deepseek-v4.1-flash"})
    policy = ContextPolicy.for_model(model)
    assert policy.work_target == 262_144
    assert ContextPolicy.for_model(model, work_context_tokens=131_072).work_target == 131_072
    assert ContextPolicy.for_model(model, work_context_tokens=1_000_000).work_target == policy.limit == 544_284
    assert ContextPolicy.for_model(None).work_target is None
    assert ContextPolicy.for_model(None, work_context_tokens=32_768).work_target == 32_768
    for value in (True, 1.5, 0, -1, 1_000_001):
        with pytest.raises(ValueError, match="work_context_tokens"):
            ContextPolicy.for_model(model, work_context_tokens=value)


def test_soft_work_target_keeps_instructions_and_latest_pair():
    meter = TokenMeter(ContextPolicy(1_000_000, 393_216, 200))
    window = ContextWindow(meter, 96_000, scheduled=True, active_work=True)
    system = {"role": "system", "content": "rules"}
    current = [{"role": "user", "content": "instructions" * 100},
               tool("run_command", "latest", {"command": "read"}),
               {"role": "tool", "tool_call_id": "latest", "content": '{"ok":true,"result":{}}'}]
    projected = window.project(system, [], current, [], dict)
    assert projected.messages == [system, *current]
    assert projected.report["budget_chars"] is None
    assert projected.report["after_tokens"] > projected.report["work_context_tokens"] == 200
    json.dumps(projected.report, allow_nan=False)


def test_256k_boundary_counts_tools_and_keeps_latest_result_when_trimming():
    meter = TokenMeter(ContextPolicy(1_000_000, 393_216))
    window = ContextWindow(meter, 96_000, scheduled=True, active_work=True)
    system = {"role": "system", "content": "rules"}
    tools = ["t" * 30_000]
    current = [{"role": "user", "content": "current"}]
    for name in ("older", "latest"):
        current += [tool("run_command", name, {"command": name}),
                    {"role": "tool", "tool_call_id": name, "content": json.dumps(
                        {"ok": True, "result": {"stdout": name * 4_000}})}]
    # TokenMeter starts at one token per three UTF-8 bytes. Include tool schemas.
    current[1]["reasoning_content"] = ""
    remaining = 262_144 - meter.estimate([system, *current]) - meter.estimate(tools)
    current[1]["reasoning_content"] = "x" * (remaining * 3)
    assert meter.estimate([system, *current]) + meter.estimate(tools) == 262_144
    assert window.project(system, [], current, tools, dict).report is None
    tools[0] += "xxx"
    projection = window.project(system, [], current, tools, dict)
    assert projection.report["before_tokens"] == 262_145
    assert projection.report["after_tokens"] <= projection.report["work_context_tokens"] == 262_144
    assert projection.messages[-2:] == current[-2:]


def test_oversized_latest_result_still_pruned_and_recovery_keeps_its_boundary():
    meter = TokenMeter(ContextPolicy(1_000_000, 393_216))
    system = {"role": "system", "content": "rules"}
    current = [{"role": "user", "content": "current"},
               tool("run_command", "last", {"command": "read"}),
               {"role": "tool", "tool_call_id": "last", "content": json.dumps(
                   {"ok": True, "result": {"stdout": "x" * 800_000}})}]
    window = ContextWindow(meter, 96_000, scheduled=True, active_work=True)
    projected = window.project(system, [], current, [], dict)
    assert json.loads(projected.messages[-1]["content"])["result"]["truncated"]
    assert projected.report["after_tokens"] <= 262_144

    current[-1]["content"] = json.dumps({"ok": True, "result": {"stdout": "x" * 24_000}})
    assert window.project(system, [], current, [], dict).report is None
    retry = ContextWindow(meter, 96_000, archive_until=len(current), scheduled=True, active_work=True)
    archived = retry.project(system, [], current, [], dict)
    assert archived.report["strategy"] == "checkpoint"
    assert current[-2] not in archived.messages and current[-1] not in archived.messages
    assert current[0] in archived.messages


def test_large_owner_window_keeps_early_observations_and_bounds_previous_turns():
    meter = TokenMeter(ContextPolicy(1_000_000, 393_216))
    window = ContextWindow(meter, 96_000, scheduled=True, active_work=True)
    system = {"role": "system", "content": "rules"}
    old = [{"role": "user", "content": "previous " * 30000}]
    current = [{"role": "user", "content": "current"}]
    for i in range(6):
        current += [tool("run_command", str(i), {"command": "read"}),
                    {"role": "tool", "tool_call_id": str(i), "content": json.dumps(
                        {"ok": True, "result": {"stdout": "x" * 22000 + "MIDDLE" + "y" * 22000}})}]
    projected = window.project(system, old, current, [], dict)
    assert old[0] not in projected.messages
    assert all(m in projected.messages for m in current)
    assert window.project(system, [], current, [], dict).report is None
    tools = ["t" * 30000]
    current[-2]["reasoning_content"] = "r" * 1_700_000
    reduced = window.project(system, [], current, tools, dict)
    assert reduced.report["reduced"]
    assert meter.estimate(reduced.messages) + meter.estimate(tools) <= meter.policy.limit
    assert "current" in str(reduced.messages)


def test_owner_memory_across_restart_answer_and_compression(tmp_path):
    class Sandbox(MemorySandbox):
        def run(self, workspace_id, command, *, inputs):
            return {"exit_code": 0, "stdout": "log" * 36000, "timed_out": False,
                    "stderr": "Ran 12 tests in 0.8s\n\nOK\n"}

    class Owner(Windows):
        identity = {"mode": "opencode", "model": "deepseek-v4.1-flash"}

        async def complete(self, messages, tools):
            data = current_delivery(messages)
            names = {t["function"]["name"] for t in tools}
            if data.get("current_work", {}).get("task_id") != self.task:
                assert "record_work_note" not in names
                return await super().complete(messages, tools)
            self.calls += 1
            assert "record_work_note" in names
            if self.calls == 1:
                return tool("run_command", "tests", {"command": "python -m unittest"})
            if self.calls == 2:
                self.large = "log" * 36000 in str(messages)
                return tool("record_work_note", "fact", {"topic": "UI", "finding": "Use the room card",
                            "source_step": 1, "next_check": "Check cancellation"})
            if self.calls == 3:
                return tool("ask_human", "question", {"source_message_id": data["task"]["source_message_id"],
                                                       "text": "Use this scope?"})
            self.after = data["work_memory"]
            return tool("submit_result", "submit", dict(submission(self.version), task_id=self.task))

    model, sandbox = Owner("list"), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, *_ = setup(client, model, sandbox, window=2)
        run_until_idle(client, queue)
        assert model.large
        question, = snapshot(client, base, OPERATOR)["questions"]
    with TestClient(service(tmp_path, model, sandbox)) as client:
        send(client, base, OPERATOR, request_id="answer", text="Yes", reply_to=question["question_id"])
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.calls == 4
        assert model.after["notes"][0]["finding"] == "Use the room card"
        assert model.after["observations"][0]["reported_tests"] == 12
        assert "loglog" not in str(model.after)
        assert len(rows(client, queue, "SELECT id FROM task_submissions")) == 1
        assert not rows(client, queue, "SELECT turn_id FROM execution_checkpoints WHERE history LIKE '%work_memory%'")


def test_private_notes_follow_action_and_live_artifact_access():
    db = sqlite3.connect(":memory:")
    journal = ExecutionJournal(db)
    db.execute("CREATE TABLE turns(id TEXT, role TEXT)")
    db.execute("CREATE TABLE work_recovery(turn_id TEXT, action_key TEXT)")
    for turn, role, action in (("original", "qa", "a"), ("answer", "qa", "a"),
                               ("new", "qa", "b"), ("other", "dev", "a")):
        db.execute("INSERT INTO turns VALUES (?,?)", (turn, role))
        db.execute("INSERT INTO work_recovery VALUES (?,?)", (turn, action))
        journal.create(turn, [])

    def save(step, name, result, args=None):
        assert journal.start_tool("original", 1, step, 0, str(step), name, json.dumps(args or {}))
        assert journal.complete_tool("original", 1, step, 0, {"ok": True, "result": result})

    readers = {"v1": {"qa"}}
    artifacts = SimpleNamespace(reference_readers=lambda team, version: readers[version])

    def restore(turn, role="qa"):
        return WorkMemory(db, SimpleNamespace(session_id=role, team_id="team"), turn, artifacts)

    memory = restore("original")
    note = {"topic": "rooms", "finding": "Use the room list"}
    save(1, "read_artifact", {"version_id": "v1"})
    for step in (0, 2, 4):
        assert not memory.record(json.dumps(dict(note, source_step=step)), 2)["ok"]
    assert not memory.record(json.dumps(dict(note, finding="password=do-not-save")), 2)["ok"]
    save(2, NOTE, memory.record(json.dumps(note), 2)["result"])
    assert memory.view(2)["notes"][0]["source_step"] == 1
    revised = dict(note, finding="Use the first available card", source_step=1)
    save(3, NOTE, memory.record(json.dumps(revised), 3)["result"])
    save(4, "update_file", {"changed": True})
    save(5, "run_command", {"stdout": "=== 3 passed in 0.18s ===", "exit_code": 2},
         {"artifact_version_ids": ["v1"]})
    save(6, "run_validation", {"mode": "probe", "exit_code": 1, "passed": True})
    save(7, "run_validation", {"mode": "test", "exit_code": 1, "passed": False,
                               "assertions": {"assertions": [{"id": "rooms", "passed": False}]},
                               "inputs": [{"version_id": "v1"}]})
    answer = restore("answer")
    view = answer.view(7)
    assert view == memory.view(7)
    assert view["notes"] == [dict(revised, step=3, predates_edit=True)]
    test, probe, command = view["observations"]
    assert test["failed_ids"] == ["rooms"]
    assert probe["exit_code"] == 1 and "passed" not in probe
    assert command["reported_status"] == "3 passed" and command["exit_code"] == 2
    assert not restore("new").view(7)
    assert not restore("other", "dev").view(7)
    readers["v1"].clear()
    assert answer.view(7) == {"last_edit_step": 4, "observations": [probe]}
    assert not answer.record(json.dumps(revised), 8)["ok"]
    db.close()
