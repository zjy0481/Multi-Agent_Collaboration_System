"""A narrower recovery is durable until it earns new evidence."""
import json

from fastapi.testclient import TestClient

from collaboration_runtime.model import ModelUnavailable
from test_delivery_priority import scheduler
from test_harness_recovery import build, service
from test_scheduler import current_delivery, tool
from test_task_results import decision, submission
from test_work_handoffs import rows, sweep
from test_workspace import MemorySandbox


class RecoveryTrial:
    def __init__(self):
        self.actions = 0
        self.instructions = []
        self.plans = {}

    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        purpose = payload["delivery"]["purpose"]
        if purpose == "task.replan":
            calls = self.plans.setdefault(payload["message"]["id"], [])
            calls.append((payload["blocker"], messages[-1]))
            return self.plan(len(self.plans), len(calls))
        if purpose == "task.assigned":
            self.actions += 1
            self.instructions.append(messages)
            if result := self.act(self.actions):
                return result
            return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})
        if payload.get("review_request"):
            sub = payload["review_request"]["submission"]
            return tool("review_result", "accept", {**decision(), "task_id": self.task, "submission_id": sub["id"]})
        return {"role": "assistant", "content": "Noted"}


def exercise(tmp_path, model):
    sandbox = MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        queue = scheduler(client)
        sandbox.prepare(client.portal.call(client.app.state.workspace.actor, owner["session_id"]).workspace_id)
        sweep(client, queue, rounds=10)
        calls = rows(client, queue, """SELECT json_extract(payload,'$.max_calls') AS maximum FROM events
            JOIN scheduled_turns USING(turn_id) WHERE purpose='task.assigned' AND type='model.input' ORDER BY seq""")
        receipts = rows(client, queue, "SELECT name, state FROM execution_receipts WHERE name='resume_work'")
        return [c["maximum"] for c in calls], sandbox, receipts, rows(client, queue, "SELECT id FROM task_submissions")


def test_repeated_lookup_and_raw_edit_do_not_disable_single_action_mode(tmp_path):
    class Trial(RecoveryTrial):
        def act(self, index):
            if index <= 2:
                raise ModelUnavailable("model request timed out")
            if index == 3:
                return tool("get_current_work", "read", {})
            if index == 4:
                proposal = tool("run_command", "ignored1", {"command": "must-not-run-1"})
                proposal["tool_calls"] += tool("run_command", "ignored2", {"command": "must-not-run-2"})["tool_calls"]
                return proposal
            if index == 5:
                return tool("create_file", "write", {"path": "result.txt", "content": "checked"})
            if index == 6:
                return tool("run_command", "check", {"command": "test -s result.txt"})

    model = Trial()
    limits, sandbox, _, submissions = exercise(tmp_path, model)
    assert limits == [8, 8, 1, 1, 1, 1, 8]
    assert len(submissions) == 1 and [c for _, c, _ in sandbox.runs] == ["test -s result.txt"]
    assert "limit of 1 tool" in json.dumps(model.instructions[4])
    assert "at most 8 tool" not in model.instructions[3][0]["content"]


def test_second_replan_without_progress_requires_a_distinct_checkable_step(tmp_path):
    original = "Build the service, interface and tests."
    details = {"completed": "No implementation verified.", "expected_result": "One result.txt file.",
               "verification": "test -s result.txt", "deferred": "Interface and release."}

    class Trial(RecoveryTrial):
        def act(self, index):
            if len(self.plans) < 2:
                raise ModelUnavailable("model request timed out PRIVATE")
            if len(list(self.plans.values())[-1]) >= 3:
                return None
            return tool("get_current_work", "lookup", {})

        def plan(self, handoff, attempt):
            if handoff == 1:
                return tool("resume_work", "legacy", {"next_step": original})
            if attempt == 1:
                return tool("resume_work", "vague", {"next_step": "Try the entire thing again."})
            if attempt == 2:
                return tool("resume_work", "same", {**details, "next_step": " BUILD the service, interface and tests! "})
            return tool("resume_work", "focus", {**details, "next_step": "Create only result.txt."})

    model = Trial()
    limits, sandbox, receipts, submissions = exercise(tmp_path, model)
    first, second = model.plans.values()
    assert len(first) == 1 and len(second) == 3
    assert second[0][0]["requires_narrower_step"] is True
    assert "PRIVATE" not in str(second)
    assert not json.loads(second[1][1]["content"])["ok"] and not json.loads(second[2][1]["content"])["ok"]
    assert all(value in str(model.instructions[-1]) for value in details.values())
    assert len(receipts) == 4 and len(submissions) == 1 and limits[-1] == 1
