"""One initial assignment, no further user or chat prompts, no live model or network."""
from collections import Counter
import json
import os
from pathlib import Path
import runpy
import time

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.model import ModelUnavailable, model_request_context
from collaboration_runtime.teams import LeadDecision
from test_collaboration import OPERATOR, auth, events, send, snapshot
from test_delegation import key, ok, terms
from test_delivery_priority import scheduler
from test_evaluation_reports import report
from test_harness_recovery import due, run_until_idle
from test_scheduler import current_delivery, tool
from test_task_results import decision
from test_workspace import MemorySandbox


class Pipeline:
    def __init__(self):
        self.tasks, self.published, self.proposals = {}, {}, {}
        self.seen, self.errors, self.transitions = [], [], []
        self.profiles, self.faults = {}, set()
        self.browser_check = False
        self.contents = [f"result {index}" for index in range(3)]
        self.assigned = False
        self.goal = None

    def open_next(self):
        index = len(self.tasks)
        owner = self.owners[index]
        dependencies = list(self.tasks.values())
        grants = {m["member_id"]: [self.files[index]] for m in self.owners[index+1:]}
        args = terms(owner["member_id"], self.reviewers[index]["member_id"],
                     deliverables=[self.files[index]], dependency_ids=dependencies, output_grants=grants)
        return tool("create_proposal", "open", {"goal_id": self.goal, "scope_id": str(index),
                                               "terms": args, "request_id": key()})

    def fail_once(self, place):
        if place not in self.faults:
            self.faults.add(place)
            raise ModelUnavailable("model decision timed out")

    async def complete(self, messages, tools):
        if not tools:
            return {"role": "assistant", "content": "交付已记录"}
        p = current_delivery(messages)
        purpose, session = (p['delivery'][k] for k in ('purpose', 'session_id'))
        self.seen.append((purpose, session))
        self.profiles[purpose] = model_request_context.get().get("profile")
        last = messages[-1]
        step = last.get('tool_call_id')
        previous = {}
        if step:
            envelope = json.loads(last['content'])
            if not envelope.get('ok'):
                self.errors.append((step, envelope))
                return {"role": "assistant", "content": "Cannot proceed"}
            previous = envelope["result"]
        if purpose == 'message' and p['message']['kind'] == 'assignment' and step is None:
            if self.goal is None:
                return tool("register_goal", "register", {"request_id": key(), "source_message_id": p["message"]["id"]})
            if not self.assigned:
                self.assigned = True
                return tool("confirm_proposal", "lead-confirm", {"proposal_id": self.proposals[0],
                                                               "expected_version": 1, "request_id": key()})
        if step == 'register':
            self.goal = previous["goal_id"]
            return self.open_next()
        if step == 'open':
            index = len(self.tasks)
            self.proposals[index] = previous["proposal_id"]
            if index == 0:
                # Omit the proposer's own required confirmation. The harness must find the gap.
                return {"role": "assistant", "content": "Waiting for the parties"}
            return tool("confirm_proposal", "lead-confirm", {"proposal_id": previous["proposal_id"],
                                                            "expected_version": 1, "request_id": key()})
        if purpose == 'delegation.proposal' and step is None:
            proposal = p["proposal"]
            args = {"proposal_id": proposal["id"], "expected_version": proposal["version"], "request_id": key()}
            if p.get('proposal_action'):
                return tool("assign_task", "dispatch", args)
            return tool("confirm_proposal", "confirm", args)
        if step in ('confirm', 'lead-confirm') and previous.get('proposal_action'):
            return tool("assign_task", "dispatch", {"proposal_id": previous["proposal_id"],
                                                   "expected_version": 1, "request_id": key()})
        if step == 'dispatch':
            self.tasks[len(self.tasks)] = previous["task_id"]
            if len(self.tasks) < 3:
                return self.open_next()
            return tool("update_goal_acceptance", "acceptance", {
                "goal_id": self.goal, "expected_revision": 1, "request_id": key(),
                "required_deliveries": [{"name": self.files[i], "task_id": t} for i, t in self.tasks.items()]})
        if purpose in ('task.assigned', 'task.ready'):
            task = p["task"]
            index = list(self.tasks.values()).index(task["id"])
            if step is None:
                expected = {self.tasks[i]: [self.published[i]] for i in range(index)}
                if p.get("dependency_outputs") != expected:
                    self.errors.append(("outdated input", task["id"], p.get("dependency_outputs"), expected))
                    return {"role": "assistant", "content": "Waiting"}
                self.transitions.append(("start", index))
                return tool("create_file", "create", {"path": self.files[index], "content": self.contents[index]})
            if step == 'create':
                readers = {self.lead["session_id"], self.reviewers[index]["session_id"],
                           *(m["session_id"] for m in self.owners[index+1:])}
                return tool("publish_artifact", "publish", {"path": self.files[index], "reader_session_ids": sorted(readers)})
            if step == 'publish':
                self.published[index] = previous["version_id"]
                if index in (0, 2):
                    self.fail_once(("publication", index))
                if self.browser_check and index == 1:
                    return tool("run_validation", "browser-check", {
                        "inputs": [{"version_id": self.published[i], "path": self.files[i]} for i in (0, 1)],
                        "command": "python3 -I qa.py room.html", "browser": True,
                        "assertion_ids": ["booking", "conflict"]})
            if step in ("publish", "browser-check"):
                receipts = []
                if step == "browser-check":
                    if not previous.get("passed") or not previous.get("inputs_unchanged"):
                        self.errors.append(("browser-check", previous))
                        return {"role": "assistant", "content": "Validation incomplete"}
                    receipts.append(previous["verification_receipt_id"])
                return tool("prepare_delivery", "prepare", {
                    "task_id": task["id"], "expected_revision": 1, "version_ids": [self.published[index]],
                    "evidence": ["Output inspected"], "evidence_versions": p.get("dependency_outputs", {}),
                    "verification_receipt_ids": receipts})
            if step == 'prepare':
                if not previous["ready"]:
                    self.errors.append(("preflight", previous["issues"]))
                else:
                    self.transitions.append(("submit", index))
                    return tool("submit_with_evidence", "submit", previous["submit_arguments"])
        if p.get("review_request"):
            sub = p["review_request"]["submission"]
            index = list(self.tasks.values()).index(sub["task_id"])
            if index == 0:
                self.fail_once(("review", index))
            self.transitions.append(("review", index))
            return tool("review_result", "review", {**decision(), "task_id": sub["task_id"], "submission_id": sub["id"]})
        if p.get('goal_close_ready'):
            if step is None:
                return tool("get_goal", "preview", {"goal_id": self.goal})
            if step == "preview":
                return tool("close_goal", "closure", {
                    "goal_id": self.goal, "request_id": key(), "expected_revision": previous["goal"]["revision"],
                    "outcome": "completed", "confirmation": previous["close_preview"]["confirmation"]})
        return {"role": "assistant", "content": "Done"}


@pytest.mark.parametrize(("scenario", "lead_role", "brief", "files"), [
    ("scenario_1", "lead", "交付应用、测试记录和发布说明", ["app.txt", "check.txt", "release.txt"]),
    ("scenario_2", "chief_editor", "整理采访、核对事实、交付稿件", ["notes.txt", "facts.txt", "article.txt"]),
    ("scenario_3", "fund_manager", "交付研究、风险检查和营销材料", ["research.txt", "risk.txt", "brief.txt"]),
], ids=["software", "newsroom", "fund"])
def test_four_roles_finish_three_deliveries_without_chat_or_manual_retries(tmp_path, scenario, lead_role, brief, files):
    async def bootstrap(_roles):
        return LeadDecision(role_id=lead_role, reason="Coordinates")

    model, sandbox = Pipeline(), MemorySandbox()
    app = create_app(model=model, sandbox=sandbox, state_dir=tmp_path, search=object(), bootstrap=bootstrap,
                     operator_token=OPERATOR, schedule=False)
    roster = next((Path(__file__).resolve().parents[1] / "test samples").glob(f"{scenario}*/01_role_initialization.md"))
    with TestClient(app) as client:
        queue = scheduler(client)
        team = ok(client.post("/v1/teams", headers=auth(OPERATOR), json={
            "request_id": key(), "roster": roster.read_text(encoding="utf-8")}))
        base = f"/v1/teams/{team['team_id']}"
        model.lead = next(m for m in team['members'] if m["member_id"] == team["lead_member_id"])
        model.owners = [m for m in team['members'] if m != model.lead]
        assert len(model.owners) == 3
        model.reviewers = [model.owners[1], model.lead, model.lead]
        model.files = files
        for member in [model.lead, *model.owners]:
            sandbox.prepare(client.portal.call(client.app.state.workspace.actor, member["session_id"]).workspace_id)
        before = snapshot(client, base, OPERATOR)['cursor']
        send(client, base, OPERATOR, request_id=key(), kind="assignment", text=brief)
        for _ in range(10):
            run_until_idle(client, queue, limit=65)
            assert not model.errors, model.errors
            goal, = snapshot(client, base, OPERATOR)["goals"]
            if goal['status'] == 'completed':
                break
            # Advance durable timer deadlines in the fixture only. Do not create work.
            due(client, queue, sweep=True)
        assert goal["status"] == "completed", (model.seen, model.transitions)

        def invocations():
            return client.portal.call(lambda: queue.db.execute(
                "SELECT COUNT(*) FROM events WHERE type='model.started'").fetchone()[0])

        finished_calls = invocations()
        for _ in range(3):
            due(client, queue, sweep=True)
            run_until_idle(client, queue)
        assert invocations() == finished_calls, "terminal confirmation must not schedule more model calls"
        assert not client.portal.call(lambda: queue.db.execute(
            "SELECT 1 FROM work_recovery WHERE state IN ('retrying','blocked','running','queued')").fetchone())
        assert model.transitions == [(s, n) for n in range(3) for s in ("start", "submit", "review")]
        assert len(model.faults) == 3
        assert model.profiles['delegation.proposal'] == 'coordination'
        assert not any(p == 'task.replan' for p, _ in model.seen)
        counts = client.portal.call(lambda: Counter(r[0] for r in queue.db.execute(
            """SELECT name FROM execution_receipts WHERE state='completed' AND json_extract(result,'$.ok')=1""")))
        for name in ("assign_task", "publish_artifact", "create_file", "submit_with_evidence", "review_result"):
            assert counts[name] == 3, counts
        assert counts["close_goal"] == 1 and counts["send_message"] == 0
        notices = [m for m in snapshot(client, base, OPERATOR)["messages"] if m.get("notice_kind") == "task.assigned"]
        assert len(notices) == 3
        sent = [d["message"] for kind, d, _ in events(client, base, OPERATOR, after=before)
                if kind == "message.created" and d["message"].get("notice_kind") == "task.assigned"]
        assert [m["id"] for m in sent] == [m["id"] for m in notices]
        facts = report(client, model.goal, OPERATOR)
        assert facts["counts"] == {"registered_tasks": 3, "accepted_tasks": 3}
        metrics = facts["latency"].get("harness", {})
        assert metrics.get("manual_retries") == 0 and metrics["recovery_attempts"] >= 1
        assert metrics["recovered_turns"] >= 1 and metrics["recovery_wait_seconds"] >= 0
        assert metrics["model_decisions"] == len(facts["latency"]["model_decisions"])
        assert metrics["total_reported_tokens"] is None
        assert 0 <= facts["time_to_first_submission_seconds"] <= facts["time_to_first_acceptance_seconds"]
        assert facts["time_to_first_acceptance_seconds"] <= facts["elapsed_seconds"]
        assert facts["request_elapsed_seconds"] == facts["elapsed_seconds"]
        assert {v["version_id"] for v in goal["terminal"]["frozen"]["final_versions"]} == set(model.published.values())
        for version in goal["terminal"]["frozen"]["final_versions"]:
            response = client.get(version["download_url"], headers=auth(OPERATOR))
            assert response.status_code == 200 and response.content.startswith(b"result ")


@pytest.mark.skipif(os.environ.get("RUN_DOCKER_TESTS") != "1" or os.environ.get("RUN_BROWSER_IMAGE_TEST") != "1",
                    reason="requires both local Docker test images")
@pytest.mark.parametrize("docker_team", ["collaboration-browser:harness-test"], indirect=True)
def test_real_scheduler_verifies_the_published_room_form_without_operator_retries(tmp_path, docker_team):
    """Exercise real timers, Docker handoffs and Chromium with the scripted team."""
    async def bootstrap(_roles):
        return LeadDecision(role_id="lead", reason="Coordinates")

    root = Path(__file__).resolve().parents[1]
    roster = next((root / "test samples").glob("scenario_1*/01_role_initialization.md"))
    qa = root / "docker/browser/smoke.py"
    model = Pipeline()
    model.browser_check = True
    model.files = ["room.html", "qa.py", "release.txt"]
    model.contents = [runpy.run_path(str(qa))["PAGE"], qa.read_text(encoding="utf-8"),
                      "Open room.html. Run qa.py room.html to check a booking and a conflict."]
    app = create_app(model=model, sandbox=docker_team, state_dir=tmp_path, search=object(),
                     bootstrap=bootstrap, operator_token=OPERATOR, schedule=True)
    with TestClient(app) as client:
        team = ok(client.post("/v1/teams", headers=auth(OPERATOR), json={
            "request_id": key(), "roster": roster.read_text(encoding="utf-8")}))
        base = f"/v1/teams/{team['team_id']}"
        model.lead = next(m for m in team["members"] if m["member_id"] == team["lead_member_id"])
        model.owners = [m for m in team["members"] if m != model.lead]
        model.reviewers = [model.owners[1], model.lead, model.lead]

        def rows(sql):
            return client.portal.call(lambda: [tuple(r) for r in app.state.runtime.db.execute(sql)])

        send(client, base, OPERATOR, request_id=key(), kind="assignment", text="交付预约页、浏览器测试及使用说明")
        deadline = time.monotonic() + 210
        while time.monotonic() < deadline:
            assert not model.errors, model.errors
            goals = snapshot(client, base, OPERATOR)["goals"]
            if goals and goals[0]["status"] == "completed" and not rows("SELECT 1 FROM turns WHERE status='running'"):
                break
            time.sleep(0.4)
        else:
            pytest.fail(f"Scheduler did not complete. Transitions {model.transitions}, errors {model.errors}")

        assert len(model.faults) == 3
        # The operator report intentionally omits private deliveries.
        # Check all roles' recovery sources directly in this isolated DB.
        recoveries = rows("""SELECT json_extract(e.payload,'$.source'), w.state FROM events e
                             JOIN work_recovery w ON w.turn_id=e.turn_id WHERE e.type='model.retry_requested'""")
        assert recoveries == [("recovery", "finished")] * 3
        actions = Counter(name for name, in rows("""SELECT name FROM execution_receipts
            WHERE state='completed' AND json_extract(result,'$.ok')=1"""))
        for name in ("assign_task", "create_file", "publish_artifact", "submit_with_evidence", "review_result"):
            assert actions[name] == 3, actions
        assert actions["close_goal"] == actions["run_validation"] == 1 and not actions["send_message"]
        frozen = goals[0]["terminal"]["frozen"]
        assert frozen["validation_summary"] == {
            "checks": 1, "covered_versions": 2, "assertions": 2, "browser_checks": 1}
        expected = {model.published[i]: body.encode() for i, body in enumerate(model.contents)}
        for version in frozen["final_versions"]:
            response = client.get(version["download_url"], headers=auth(OPERATOR))
            assert response.status_code == 200 and response.content == expected.pop(version["version_id"])
        assert not expected
        assert not rows("SELECT 1 FROM work_recovery WHERE state!='finished'")
        calls = rows("SELECT COUNT(*) FROM events WHERE type='model.started'")
        time.sleep(11)  # The real maintenance sweep runs every 10 seconds.
        assert rows("SELECT COUNT(*) FROM events WHERE type='model.started'") == calls
        assert not rows("SELECT 1 FROM work_recovery WHERE state!='finished'")
