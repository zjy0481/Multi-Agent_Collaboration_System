"""Use real scheduled deliveries with deterministic, clock-free model decisions."""
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import ModelUnavailable
from test_collaboration import OPERATOR, auth, snapshot
from test_delegation import ok
from test_delivery_priority import scheduler
from test_harness_recovery import build, due, service, run_until_idle, workflow
from test_scheduler import current_delivery, tool
from test_task_results import decision, submission
from test_workspace import MemorySandbox


class Windows:
    def __init__(self, strategy):
        self.strategy = strategy
        self.calls = 0
        self.replans = []
        self.instructions = []

    async def complete(self, messages, tools):
        p = current_delivery(messages)
        purpose = p["delivery"]["purpose"]
        if purpose == "task.replan":
            self.replans.append(p)
        if p.get("review_request"):
            sub = p["review_request"]["submission"]
            return tool("review_result", "review", {**decision(), "task_id": self.task,
                                                   "submission_id": sub["id"]})
        if purpose == "task.assigned":
            self.calls += 1
            n = self.calls
            self.instructions.append(messages[0]['content'])
            if self.strategy == 'finish' and n == 43:
                return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})
            if self.strategy == 'list':
                return tool("list_artifacts", str(n), {})
            if n % 2 == 0:
                command = {
                    "noop": 'python -c "pass"', "shell": 'sh -c "true"', "other": "test -s other.txt",
                }.get(self.strategy, "test -s work.txt")
                return tool("run_command", str(n), {"command": command})
            return tool("create_file" if n == 1 else "update_file", str(n), {
                "path": "work.txt", "content": "unchanged" if self.strategy == "same" else f"stage {n}"})
        return {"role": "assistant", "content": "Done"}


def setup(client, model, sandbox, window):
    base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
    queue = scheduler(client)
    queue.runtime.max_steps = window
    actor = client.portal.call(client.app.state.workspace.actor, owner["session_id"])
    sandbox.prepare(actor.workspace_id)
    return queue, base, tokens[owner['member_id']], lead


def event_data(client, queue, kind):
    return client.portal.call(lambda: [json.loads(r[0]) for r in queue.db.execute(
        """SELECT payload FROM events e JOIN scheduled_turns s ON e.turn_id=s.turn_id
           WHERE type=? AND s.purpose='task.assigned' ORDER BY e.seq""", (kind,))])


def test_verified_changes_can_cross_twenty_and_forty_steps_without_chat(tmp_path):
    model, sandbox = Windows("finish"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        assert model.calls == 43
        assert len(sandbox.runs) == 21
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))['status'] == 'accepted'
        assert [e['step'] for e in event_data(client, queue, 'model.step_limit')] == [20, 40]
        assert [e['step'] for e in event_data(client, queue, 'work.budget_warning')] == [16, 36]
        assert "4 decisions" in model.instructions[16]
        assert len(event_data(client, queue, "work.progress")) >= 21
        assert not model.replans


@pytest.mark.parametrize("strategy", ["list", "same", "noop", "shell", "other"])
def test_unproductive_loops_narrow_then_request_one_private_replan(tmp_path, strategy):
    model, sandbox = Windows(strategy), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, lead = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        for _ in range(3):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert 12 <= model.calls <= 15
        assert len(event_data(client, queue, "work.narrowed")) == 1
        assert len(event_data(client, queue, "work.stalled")) == 1
        assert len(model.replans) == 1 and model.replans[0]["delivery"]["session_id"] == lead["session_id"]
        assert model.replans[0]["task"]["id"] == model.task
        assert all("重排" not in m["text"] and "/retry" not in m["text"]
                   for m in snapshot(client, base, OPERATOR)["messages"])
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))['status'] == 'ready'
        assert next(iter(workflow(client, base).values()))["status"] == "blocked"


def test_even_continuous_progress_has_a_hard_limit(tmp_path):
    model, sandbox = Windows("always"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=2)
        run_until_idle(client, queue)
        assert model.calls == 8
        assert [e['granted_steps'] for e in event_data(client, queue, 'model.step_limit')] == [4, 6, 8, 8]
        assert next(iter(workflow(client, base).values()))["status"] == 'blocked'
        assert len(model.replans) == 1


def test_replan_is_one_obligation_and_recovers_a_transient_lead_failure(tmp_path):
    class LeadTimeout(Windows):
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "task.replan" and not self.replans:
                self.replans.append(p)
                raise ModelUnavailable("model decision timed out")
            return await super().complete(messages, tools)

    model, sandbox = LeadTimeout("list"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, _, lead = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        assert len(model.replans) == 1
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert len(model.replans) == 2
        assert model.replans[0]["delivery"]["event_id"] == model.replans[1]["delivery"]["event_id"]
        assert model.replans[1]["delivery"]["session_id"] == lead["session_id"]
        assert model.calls == 12
        for _ in range(3):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert len(model.replans) == 2
        assert next(iter(workflow(client, base).values()))["status"] == "blocked"
