"""Four roles, one tiny text fixture and a three-timeout incident. No provider or live task."""
from collections import Counter
import json
import time

from fastapi.testclient import TestClient
import pytest

from collaboration_runtime.model import ModelUnavailable, model_request_context
from collaboration_runtime.validation_tools import validation_receipt
from test_collaboration import OPERATOR, auth, send, snapshot
from test_delegation import key, ok, terms
from test_delivery_priority import scheduler
from test_evaluation_reports import report
from test_harness_pipeline import Pipeline
from test_harness_recovery import due, run_until_idle, service
from test_scheduler import current_delivery, tool
from test_workspace import MemorySandbox


class LinesSandbox(MemorySandbox):
    def run_validation(self, workspace_id, *, inputs, manifest, command, mode, assertion_ids,
                       expected_exit_codes, **kwargs):
        # A local test double for the process, using the actual authorized immutable file.
        source, = inputs.values()
        passed = source.read_bytes().splitlines() == [b"one", b"two"]
        check = {"total": 1, "passed": int(passed), "failed": int(not passed),
                 "assertions": [{"id": "two-lines", "passed": passed}]}
        return validation_receipt({
            "execution_status": "exited", "process_started": True, "exit_code": int(not passed),
            "timed_out": False, "stdout": "HARNESS_ASSERTIONS " + json.dumps(check), "stderr": "",
            "inputs_verified": True, "inputs_unchanged": True,
        }, inputs=manifest, command=command, mode=mode, assertion_ids=assertion_ids,
            expected_exit_codes=expected_exit_codes, package=None, image="in-memory", timeout=5)


class Incident(Pipeline):
    def __init__(self, planned):
        super().__init__()
        self.planned = planned
        self.sizes = []
        self.exhausted_at = None
        self.coordinator_delays = []
        self.files = ["lines.txt", "check.txt", "release.txt"]
        self.contents = ["one\ntwo\n", "Both lines checked", "Release notes"]

    def fail_once(self, place):
        # Replace the original fixture's independent one-off failures.
        pass

    def open_next(self):
        if not self.planned:
            return super().open_next()
        items = []
        for i, name in enumerate(self.files):
            grants = {m["member_id"]: [name] for m in self.owners[i + 1:]}
            contract = terms(self.owners[i]["member_id"], self.reviewers[i]["member_id"],
                             deliverables=[name], output_grants=grants)
            if i == 1:
                contract["verification"] = "tests"
            items.append({"key": f"k{i}", "name": name, "terms": contract,
                          "depends_on": [f"k{j}" for j in range(i)]})
        return tool("plan_delivery", "plan", {"goal_id": self.goal, "expected_revision": 1,
                                             "items": items, "request_id": key()})

    async def complete(self, messages, tools):
        reply = await self.respond(messages, tools)
        names = {t["function"]["name"] for t in tools}
        for call in reply.get("tool_calls", []):
            if call["function"]["name"] not in names:
                self.errors.append(("missing stage tool", call["function"]["name"]))
        return reply

    async def respond(self, messages, tools):
        if not tools:
            return await super().complete(messages, tools)
        p = current_delivery(messages)
        purpose = p["delivery"]["purpose"]
        last = messages[-1]
        step = last.get("tool_call_id")
        if purpose == "task.replan":
            # Time from throwing the third error until a real Lead decision.
            assert self.exhausted_at is not None and p["delivery"]["session_id"] == self.lead["session_id"]
            self.coordinator_delays.append(round(time.monotonic() - self.exhausted_at, 3))
            return tool("resume_work", "resume", {"next_step": "Publish the saved lines.txt without recreating it."})
        if self.planned:
            if p.get("plan_action"):
                action = p["plan_action"]
                return tool("update_goal_acceptance", "agreement", {"goal_id": self.goal, "request_id": key(),
                    "expected_revision": action["revision"], "required_deliveries": action["required_deliveries"]})
            if step in ("plan", "dispatch"):
                envelope = json.loads(last["content"])
                if not envelope["ok"]:
                    self.errors.append((step, envelope))
                elif step == "dispatch":
                    self.tasks[len(self.tasks)] = envelope["result"]["task_id"]
                return {"role": "assistant", "content": "Waiting for the next formal action."}
        if purpose in ("task.assigned", "task.ready"):
            task = p["task"]
            index = self.files.index(task["terms"]["deliverables"][0])
            if index == 0:
                if (step == "create" or self.sizes) and len(self.sizes) < 3:
                    self.sizes.append({"chars": len(json.dumps([messages, tools], ensure_ascii=False)),
                                       "profile": model_request_context.get().get("profile")})
                    if len(self.sizes) == 3:
                        self.exhausted_at = time.monotonic()
                    raise ModelUnavailable("model request timed out")
                if last["role"] == "user" and "lead_next_step" in last["content"]:
                    return tool("publish_artifact", "publish", {"path": self.files[0], "reader_session_ids":
                        [member["session_id"] for member in [self.lead, *self.owners[1:]]]})
                if len(self.sizes) == 3 and "x" * 48_800 in json.dumps(messages):
                    self.errors.append(("expanded after recovery", step))
            if index == 1 and step == "publish":
                self.published[1] = json.loads(last["content"])["result"]["version_id"]
                return tool("run_validation", "browser-check", {"inputs": [{"version_id": self.published[0]}],
                    "command": "check-two-lines", "assertion_ids": ["two-lines"]})
        reply = await super().complete(messages, tools)
        if reply.get("tool_calls", [{}])[0].get("id") == "create" and not self.sizes:
            reply["reasoning_content"] = "x" * 48_800
        return reply


def replay(path, *, planned=False, real_waits=False):
    model, sandbox = Incident(planned), LinesSandbox()
    with TestClient(service(path, model, sandbox)) as client:
        queue = scheduler(client)
        roles = [{"role_id": role, "name": role, "prompt": "Act as " + role}
                 for role in ["lead", "developer", "tester", "release"]]
        team = ok(client.post("/v1/teams", headers=auth(OPERATOR), json={"request_id": key(),
                        "name": "离线文本测试", "roles": roles}))
        base = f"/v1/teams/{team['team_id']}"
        model.lead = next(m for m in team["members"] if m["member_id"] == team["lead_member_id"])
        model.owners = [m for m in team["members"] if m != model.lead]
        model.reviewers = [model.owners[1], model.lead, model.lead]
        for member in team["members"]:
            sandbox.prepare(client.portal.call(client.app.state.workspace.actor, member["session_id"]).workspace_id)
        start = time.monotonic()
        send(client, base, OPERATOR, request_id=key(), kind="assignment", text="交付两行清单、测试记录和发布说明")
        for _ in range(12):
            run_until_idle(client, queue, limit=75)
            goal, = snapshot(client, base, OPERATOR)["goals"]
            if goal["status"] != "active":
                break
            if real_waits:
                deadline = client.portal.call(lambda: queue.db.execute(
                    "SELECT MIN(next_at) FROM work_recovery WHERE state='retrying'").fetchone()[0])
                if deadline:
                    time.sleep(max(0, deadline - time.time()))
                queue.runtime.recovery.next_sweep = 0
            else:
                due(client, queue, sweep=True)
        elapsed = time.monotonic() - start
        facts = report(client, model.goal, OPERATOR)
        actions = client.portal.call(lambda: Counter(r[0] for r in queue.db.execute(
            "SELECT name FROM execution_receipts")))
        return {"goal": goal["status"], "counts": facts["counts"], "elapsed": round(elapsed, 3),
                "first_submission": facts["time_to_first_submission_seconds"],
                "first_acceptance": facts["time_to_first_acceptance_seconds"],
                "coordinator_delays": model.coordinator_delays,
                "sizes": model.sizes, "errors": model.errors, "actions": actions,
                "metrics": facts["latency"]["harness"], "questions": len(facts["human_waits"])}


@pytest.mark.parametrize("planned", [False, True], ids=["incremental", "declared-plan"])
def test_four_roles_resume_through_validation_release_and_closure(tmp_path, planned):
    sample = replay(tmp_path, planned=planned)
    assert not sample["errors"], sample
    assert sample["goal"] == "completed", sample
    assert sample["counts"] == {"registered_tasks": 3, "accepted_tasks": 3}
    assert all(s["profile"] == "work" for s in sample["sizes"])
    assert len(sample["sizes"]) == 3 and sample["sizes"][2]["chars"] < sample["sizes"][0]["chars"]
    delay, = sample["coordinator_delays"]
    assert 0 <= delay < 30
    metrics = sample["metrics"]
    assert (metrics["recovery_attempts"], metrics["automatic_recovery_turns"], metrics["recovered_turns"]) == (2, 1, 1)
    assert metrics["replan_requests"] == 1
    assert sample["questions"] == 0
    for field in ("manual_retries", "operator_nudges", "operator_supplements", "clarification_answers",
                  "authorization_requests", "environment_help_requests"):
        assert metrics[field] == 0
    assert 0 <= sample["first_submission"] <= sample["first_acceptance"]
    for name in ("assign_task", "create_file", "publish_artifact", "submit_with_evidence", "review_result"):
        assert sample["actions"][name] == 3
    for name in ("resume_work", "run_validation", "close_goal"):
        assert sample["actions"][name] == 1
    assert sample["actions"]["plan_delivery"] == int(planned)
