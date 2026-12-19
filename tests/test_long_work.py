"""Long scheduled work retains its obligations and has a finite owner/Lead loop."""
import json

from fastapi.testclient import TestClient

from collaboration_runtime import recovery
from collaboration_runtime.compaction import ContextWindow, archived_repeats
from collaboration_runtime.context_budget import ContextPolicy, TokenMeter
from collaboration_runtime.context_window import size
from collaboration_runtime.sandbox import DockerSandbox
from collaboration_runtime.scheduler import _delivery_guidance
from test_collaboration import OPERATOR, auth, send, snapshot
from test_delegation import key
from test_delivery_priority import scheduler
from test_harness_recovery import build, run_until_idle, service
from test_progress_budget import Windows, setup
from test_scheduler import current_delivery, tool
from test_task_results import decision, ok, publish, review, submission, submit
from test_work_handoffs import rows
from test_workspace import MemorySandbox


def test_return_terms_and_live_browser_survive_window_without_rewriting_checkpoint(tmp_path):
    class Owner(Windows):
        def __init__(self):
            super().__init__("list")
            self.inputs = []

        async def complete(self, messages, tools):
            delivery = current_delivery(messages)
            if delivery.get("current_return"):
                self.inputs.append(delivery)
                if len(self.inputs) == 1:
                    # Change the configuration after delivery, without running Docker.
                    queue.runtime.sandbox = DockerSandbox(tmp_path, browser_image="local-browser")
                    return tool("list_artifacts", "read", {})
                return tool("submit_result", "submit", {**submission(replacement), "task_id": task})
            if delivery["delivery"]["purpose"] == "task.assigned":
                return {"role": "assistant", "content": "Already submitted."}
            return await super().complete(messages, tools)

    model = Owner()
    with TestClient(service(tmp_path, model, MemorySandbox())) as client:
        base, lead, owner, reviewer, tokens, _, task, version = build(client)
        model.task = task
        endpoint = base + "/tasks/" + task
        sub = ok(submit(client, endpoint, tokens[owner["member_id"]], submission(version)))
        long_check = "Verify the result. " * 12 + "Include the last room."
        feedback = {**decision("returned"), "expected": long_check, "recheck_items": [long_check]}
        ok(review(client, endpoint, tokens[reviewer["member_id"]], sub["submission_id"], feedback))
        replacement = publish(client, base, owner, [lead, reviewer], b"fixed", version["artifact_id"])
        queue = scheduler(client)
        queue.runtime.max_steps = 1
        run_until_idle(client, queue)
        first, second = model.inputs
        for delivery in (first, second):
            work = delivery["current_work"]
            assert work["submission_id"] == sub["submission_id"]
            assert work["return_instructions"]["recheck_items"] == [long_check]
            assert work["return_instructions"]["expected"] == long_check
            assert work["return_instructions"]["unmet_criteria"] == [1]
            assert "submit_with_evidence" in work["next_actions"]
        assert "browser=true" not in str(first["platform_guidance"])
        assert "browser=true" in str(second["platform_guidance"])
        saved = rows(client, queue, """SELECT history FROM execution_checkpoints
            JOIN scheduled_turns USING(turn_id) WHERE purpose='task.returned'""")
        assert saved and all("current_work" not in json.loads(json.loads(r["history"])[0]["content"]) for r in saved)
        assert ok(client.get(endpoint, headers=auth(tokens[owner["member_id"]])))["status"] == "accepted"


def test_replacement_guidance_includes_live_environment(tmp_path):
    payload = {"delivery": {"purpose": "task.needs_recheck"}, "recheck": {"action": "replace_result"}}
    guidance = _delivery_guidance(payload, sandbox=DockerSandbox(tmp_path, browser_image="local-browser"))
    assert "browser=true" in guidance["recheck"] and "network disabled" in guidance["recheck"]


def test_current_archives_are_bounded_without_losing_corrections_or_replaying_commands():
    system = {"role": "system", "content": "Rules"}
    user = {"role": "user", "content": "Original task"}
    correction = {"role": "user", "content": "Keep the revised path."}
    current = [user]
    window = ContextWindow(TokenMeter(ContextPolicy(1000000, 393216)), 12000, scheduled=True)
    for i in range(160):
        if i == 80:
            current.append(correction)
        current.extend([tool("run_command", str(i), {"command": f"cat file{i}"}),
                        {"role": "tool", "tool_call_id": str(i), "content": json.dumps({
                            "ok": True, "result": {"stdout": "a" * 1200, "exit_code": 0}})}])
    original = json.dumps(current)
    projected = window.project(system, [], current, [], lambda: {"history_compacted": True})
    messages = projected.messages
    assert size(messages) <= 12000
    assert messages.index(user) < messages.index(correction) < messages.index(current[-2])
    assert messages[-4:] == current[-4:]
    assert json.dumps(current) == original
    assert archived_repeats(current, messages, current[1]) == []  # before the correction
    assert archived_repeats(current, messages, current[current.index(correction) + 1]) == [0]

    # A huge *old* index must not force the latest fitting result into an archive.
    small = ContextWindow(TokenMeter(ContextPolicy(8192, 2048)), 12000, scheduled=True)
    assert small.project(system, [], current, [], lambda: {}).messages[-2:] == current[-2:]

    # The old index plus the last *archived* exchange would fit too. Prefer the actual result.
    latest = {**current[-1], "content": json.dumps({"ok": True, "result": {"stdout": "z" * 8000}})}
    subset = [*current[:49], current[-2], latest]
    small = ContextWindow(TokenMeter(ContextPolicy(8192, 2048)), 96000, scheduled=True)
    assert small.project(system, [], subset, [], lambda: {}).messages[-2:] == subset[-2:]
    text = {"role": "assistant", "content": "Still checking", "reasoning_content": "r" * 4000}
    after = small.project(system, [], [*subset, text, correction], [], lambda: {})
    assert latest in after.messages and correction in after.messages


def test_refocus_does_not_displace_fitting_latest_tool_result():
    system = {"role": "system", "content": "rules"}
    user = {"role": "user", "content": "Original instructions"}
    recent = [tool("run_command", "latest", {"command": "check"}),
              {"role": "tool", "tool_call_id": "latest",
               "content": json.dumps({"ok": True, "result": {"stdout": "r" * 7200}})}]
    window = ContextWindow(TokenMeter(ContextPolicy(49152, 12288)), 12000, scheduled=True)
    view = window.project(system, [], [user, *recent], [], lambda: {}, refocus=True)
    assert view.messages[-2:] == recent


class EndlessRead(Windows):
    def __init__(self, *, lead_loops=False):
        super().__init__("list")
        self.lead_loops = lead_loops

    async def complete(self, messages, tools):
        delivery = current_delivery(messages)
        purpose = delivery.get("work_purpose", delivery["delivery"]["purpose"])
        if purpose == "task.assigned":
            self.calls += 1
            return tool("list_artifacts", str(self.calls), {})
        if purpose == "task.replan":
            self.replans.append((self.calls, delivery["blocker"]))
            if self.lead_loops:
                return tool("get_task", str(len(self.replans)), {"task_id": self.task})
            return tool("resume_work", "focus", {"next_step": "Verify and submit the existing draft."})
        return await super().complete(messages, tools)


def test_owner_has_two_finite_extensions_then_stops(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "OWNER_STEPS", 5)
    monkeypatch.setattr(recovery, "DIRECTED_STEPS", 3)
    model, sandbox = EndlessRead(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, *_ = setup(client, model, sandbox, window=4)
        run_until_idle(client, queue, limit=14)
        assert [step for step, _ in model.replans] == [5, 8]
        assert model.calls == 11
        assert all(b["can_resume"] for _, b in model.replans)
        assert rows(client, queue, """SELECT reason FROM work_recovery JOIN scheduled_turns USING(turn_id)
            WHERE purpose='task.assigned'""") == [{"reason": "exhausted"}]


def test_lead_cannot_replan_forever(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "OWNER_STEPS", 4)
    monkeypatch.setattr(recovery, "REPLAN_STEPS", 3)
    model, sandbox = EndlessRead(lead_loops=True), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, *_ = setup(client, model, sandbox, window=4)
        run_until_idle(client, queue, limit=8)
        assert model.calls == 4
        assert len(model.replans) == 3
        assert rows(client, queue, "SELECT outcome FROM work_handoffs") == [{"outcome": "failed"}]


def test_text_only_final_decision_uses_same_boundary_without_an_extra_retry(tmp_path, monkeypatch):
    class Text(EndlessRead):
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] in ("task.assigned", "task.replan"):
                return {"role": "assistant", "content": "Still working."}
            return await super().complete(messages, tools)

    monkeypatch.setattr(recovery, "OWNER_STEPS", 1)
    monkeypatch.setattr(recovery, "REPLAN_STEPS", 1)
    model, sandbox = Text(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, *_ = setup(client, model, sandbox, window=20)
        run_until_idle(client, queue)
        assert rows(client, queue, "SELECT outcome FROM work_handoffs") == [{"outcome": "failed"}]
        assert not rows(client, queue, """SELECT type FROM events JOIN scheduled_turns USING(turn_id)
            WHERE purpose IN ('task.assigned','task.replan') AND type IN ('work.unfinished','work.nudged')""")


def test_answer_and_restart_keep_remaining_directed_steps(tmp_path, monkeypatch):
    class Question(EndlessRead):
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "clarification.resume":
                # The inherited direction belongs in the current delivery. A new
                # direction later in this turn is already a pinned host message.
                if self.calls == 6:
                    self.after_answer = p
                self.instructions.append("Verify and submit the existing draft." in str(messages))
            if p["delivery"]["purpose"] == "task.assigned" and self.calls == 5:
                self.calls += 1
                return tool("ask_human", "clarify", {
                    "source_message_id": p["task"]["source_message_id"], "text": "Use CSV?"})
            return await super().complete(messages, tools)

    monkeypatch.setattr(recovery, "OWNER_STEPS", 5)
    monkeypatch.setattr(recovery, "DIRECTED_STEPS", 3)
    model, sandbox = Question(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue, base, *_ = setup(client, model, sandbox, window=2)
        run_until_idle(client, queue)
        question, = snapshot(client, base, OPERATOR)["questions"]
        assert model.calls == 6
    with TestClient(service(tmp_path, model, sandbox)) as client:
        send(client, base, OPERATOR, request_id=key(), text="Yes", reply_to=question["question_id"])
        queue = scheduler(client)
        queue.runtime.context_chars = 4000
        run_until_idle(client, queue, limit=12)
        assert [step for step, _ in model.replans] == [5, 8]
        assert model.calls == 11
        assert model.after_answer["lead_direction"]["next_step"] == "Verify and submit the existing draft."
        assert model.instructions == [True] * 5
