"""A model turn, a checkpoint and a completed obligation are different events."""
from fastapi.testclient import TestClient

from test_collaboration import OPERATOR, auth, snapshot
from test_delegation import ok
from test_delivery_priority import run_one, scheduler
from test_harness_recovery import due, run_until_idle, service, workflow
from test_progress_budget import Windows, event_data, setup
from test_scheduler import current_delivery, tool
from test_task_results import submission
from test_work_handoffs import rows
from test_workspace import MemorySandbox


class LongBuild(Windows):
    async def complete(self, messages, tools):
        if current_delivery(messages)["delivery"]["purpose"] != "task.assigned":
            return await super().complete(messages, tools)
        self.calls += 1
        n = self.calls
        self.instructions.append(messages[0]["content"])
        if n == 2 or n == 12:
            return tool("create_file", str(n), {
                "path": "server.py" if n == 2 else "index.html", "content": "saved"})
        if n == 3:
            return tool("run_command", str(n), {"command": "python3 -m py_compile server.py && echo ok"})
        if n <= 11:
            return tool("run_command", str(n), {"command": "sed -n '1,10p' server.py" if n > 1 else "pwd"})
        if n <= 84:
            return tool("list_artifacts", str(n), {})
        return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})


def test_no5_crosses_four_windows_without_a_progress_gate_or_replayed_writes(tmp_path):
    model, sandbox = LongBuild("list"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        assert model.calls == 85
        assert not model.replans
        assert [e["step"] for e in event_data(client, queue, "work.checkpoint")] == [20, 40, 60, 80]
        for kind in ("work.narrowed", "work.stalled", "model.retry_requested", "model.step_limit"):
            assert not event_data(client, queue, kind)
        assert not any("No new verified progress" in text for text in model.instructions)
        assert len(sandbox.runs) == 10
        writes = rows(client, queue, """SELECT step FROM execution_receipts
            WHERE name='create_file' AND state='completed' ORDER BY step""")
        assert [item["step"] for item in writes] == [2, 12]
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"


def test_tool_batch_breaks_a_stop_streak_and_review_can_pass_sixty_decisions(tmp_path):
    class Review(Windows):
        checks = 0

        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            if payload["delivery"]["purpose"] == "task.assigned":
                self.calls += 1
                if self.calls == 3:
                    return tool("list_artifacts", "inspect", {})
                if self.calls < 6:
                    return {"role": "assistant", "content": "Preparing the handoff."}
                return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})
            if payload.get("review_request"):
                self.checks += 1
                if self.checks in (21, 41):
                    return tool("record_review_progress", str(self.checks), {
                        "updates": [{"criterion": 1, "status": "pending", "evidence": "Output located"}],
                        "next_criterion": 1, "next_check": "Verify the submitted output",
                    })
                if self.checks < 60:
                    return tool("list_artifacts", str(self.checks), {})
                if self.checks == 60:
                    return {"role": "assistant", "content": "My checks are complete."}
                self.reminder = messages[0]["content"]
            return await super().complete(messages, tools)

    model, sandbox = Review("list"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=20)
        for _ in range(5):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert model.calls == 6 and not model.replans
        assert len(event_data(client, queue, "work.nudged")) == 4
        assert model.checks == 61 and "review_result" in model.reminder
        assert "当前目标尚未完成" in model.reminder
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"


def test_stopping_on_a_window_boundary_resumes_with_a_system_nudge_only(tmp_path):
    class StopOnce(Windows):
        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] != "task.assigned":
                return await super().complete(messages, tools)
            self.calls += 1
            self.instructions.append(messages[0]["content"])
            if self.calls == 1:
                return tool("list_artifacts", "inspect", {})
            if self.calls == 2:
                return {"role": "assistant", "content": "I will continue later."}
            self.users = [m["content"] for m in messages if m["role"] == "user"]
            return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})

    model, sandbox = StopOnce("list"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=2)
        run_until_idle(client, queue)
        assert model.calls == 2
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        queue.runtime.max_steps = 2
        due(client, queue, sweep=True)
        run_until_idle(client, queue)
        assert model.calls == 3
        assert len(event_data(client, queue, "work.nudged")) == 1
        assert "当前目标尚未完成" in model.instructions[2]
        assert all("当前目标尚未完成" not in m for m in model.users)
        assert all("当前目标尚未完成" not in m["text"] for m in snapshot(client, base, OPERATOR)["messages"])
        assert not model.replans
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"


def test_budget_pause_releases_session_and_preserves_a_single_checkpoint(tmp_path, monkeypatch):
    from test_goal_model_limits import configure
    configure(monkeypatch, max_goal_model_decisions=2)
    model, sandbox = Windows("list"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, _, _ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue, limit=8)
        assert model.calls == 1
        entry, = workflow(client, base).values()
        assert entry["status"] == "blocked" and "额度" in entry["detail"]
        assert not rows(client, queue, "SELECT id FROM turns WHERE status IN ('running','recoverable')")
        for _ in range(3):
            due(client, queue, sweep=True)
            assert client.portal.call(queue._claim_one) is None
        assert len(event_data(client, queue, "model.admitted")) == 1

    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        assert client.portal.call(queue._claim_one) is None
        pause, = rows(client, queue, "SELECT pause_id FROM goal_budget_pauses WHERE decision IS NULL")
        url = f"{base}/budget-requests/{pause['pause_id']}/decision"
        assert client.post(url, headers=auth(OPERATOR), json={"decision": "continue"}).is_success
        client.portal.call(run_one, queue)
        assert model.calls == 3
        assert len(event_data(client, queue, "model.admitted")) == 3
        assert not event_data(client, queue, "model.retry_requested")
        assert len(rows(client, queue, "SELECT id FROM turns JOIN scheduled_turns ON id=turn_id "
                        "WHERE purpose='task.assigned'")) == 1


def test_lead_that_only_replies_gets_a_chance_to_resume_the_original_task(tmp_path):
    class Coordinate(Windows):
        async def complete(self, messages, tools):
            purpose = current_delivery(messages)["delivery"]["purpose"]
            if purpose == "task.replan":
                self.replans.append(messages[0]["content"])
                if len(self.replans) == 1:
                    return {"role": "assistant", "content": "Please keep going."}
                self.required = next(t["function"]["parameters"]["required"] for t in tools
                                     if t["function"]["name"] == "resume_work")
                return tool("resume_work", "resume", {"next_step": "Submit the existing version."})
            if purpose == "task.assigned":
                self.calls += 1
                if self.calls <= 3:
                    return {"role": "assistant", "content": "I will check."}
                return tool("submit_result", "submit", {**submission(self.version), "task_id": self.task})
            return await super().complete(messages, tools)

    model, sandbox = Coordinate("stop"), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, token, _ = setup(client, model, sandbox, window=3)
        for _ in range(6):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert model.calls == 4
        assert model.required == ["next_step"]
        assert len(model.replans) == 2 and "当前目标尚未完成" in model.replans[-1]
        assert rows(client, queue, "SELECT outcome FROM work_handoffs") == [{"outcome": "resumed"}]
        assert ok(client.get(f"{base}/tasks/{model.task}", headers=auth(token)))["status"] == "accepted"
