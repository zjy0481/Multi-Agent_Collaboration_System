"""Recovery constraints depend on request health and permissions."""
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


def test_first_successful_decision_restores_normal_calls_after_consecutive_failures(tmp_path):
    class Trial(RecoveryTrial):
        def act(self, index):
            if index <= 2:
                raise ModelUnavailable("model request timed out")
            if index == 3:
                return tool("get_current_work", "read", {})
            if index == 4:
                proposal = tool("run_command", "ignored1", {"command": "check-1"})
                proposal["tool_calls"] += tool("run_command", "ignored2", {"command": "check-2"})["tool_calls"]
                return proposal
            if index == 5:
                return tool("create_file", "write", {"path": "result.txt", "content": "checked"})
            if index == 6:
                return tool("run_command", "check", {"command": "test -s result.txt"})

    model = Trial()
    limits, sandbox, _, submissions = exercise(tmp_path, model)
    assert limits == [8, 8, 1, 8, 8, 8, 8]
    assert len(submissions) == 1
    assert [c for _, c, _ in sandbox.runs] == ["check-1", "check-2", "test -s result.txt"]
    assert "at most 8 tool" in model.instructions[3][0]["content"]


def test_lead_may_repeat_a_step_and_add_optional_guidance(tmp_path):
    original = "Build the service, interface and tests."
    details = {"verification": "test -s result.txt"}

    class Trial(RecoveryTrial):
        def act(self, index):
            if len(self.plans) < 2:
                raise ModelUnavailable("model request timed out PRIVATE")
            return None

        def plan(self, handoff, attempt):
            return tool("resume_work", "resume", {"next_step": original, **(details if handoff == 2 else {})})

    model = Trial()
    limits, sandbox, receipts, submissions = exercise(tmp_path, model)
    first, second = model.plans.values()
    assert len(first) == len(second) == 1
    assert "requires_narrower_step" not in second[0][0]
    assert "PRIVATE" not in str(second)
    assert all(value in str(model.instructions[-1]) for value in details.values())
    assert len(receipts) == 2 and len(submissions) == 1
