"""Exercise the scheduler, profiled model requests, tool receipts and formal review together."""
import json
import os

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import model_request_context
from test_collaboration import OPERATOR, auth
from test_delegation import ok
from test_evaluation_reports import report
from test_harness_recovery import build, service, run_until_idle
from test_delivery_priority import scheduler
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import decision, submission
from test_validation_tools import emit
from test_work_tools import delivery_args


def test_attempt_usage_and_command_failures_are_safe_and_distinguishable(tmp_path):
    class Exit(Sandbox):
        def run(self, workspace_id, command, **kwargs):
            return {**super().run(workspace_id, command, **kwargs), "exit_code": 7}

    class Inspect:
        seen = []

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            purpose = p["delivery"]["purpose"]
            ctx = model_request_context.get()
            self.seen.append((purpose, ctx.get('profile')))
            if callable(record := ctx.get("record_attempt")):
                record({"attempt": 1, "status": "success", "http_status": 200, "duration_ms": 12.5,
                        "decision_remaining_ms": 2000, "usage": {"prompt_tokens": 30, "completion_tokens": 6,
                        "total_tokens": 36, "raw": "DONT_LOG", "cached_tokens": -1}, "text": "DONT_LOG"})
            if purpose == 'task.assigned' and messages[-1]['role'] == 'user':
                return tool("run_command", "nonzero", {"command": "deliberate-failure"})
            return {"role": "assistant", "content": "Done"}

    model = Inspect()
    with TestClient(service(tmp_path, model, Exit())) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert ('message', 'work') in model.seen and ('task.assigned', 'work') in model.seen
        timings = client.portal.call(lambda: [json.loads(row[0]) for row in queue.db.execute(
            "SELECT payload FROM events WHERE type='model.attempt'")])
        assert len(timings) == len(model.seen)
        assert 'DONT_LOG' not in json.dumps(timings)
        assert all(x['usage'] == {"prompt_tokens": 30, "completion_tokens": 6, "total_tokens": 36}
                   for x in timings)
        latency = report(client, goal, OPERATOR)['latency']
        command, = [t for t in latency['tools'] if t.get('exit_code') == 7]
        assert command['command_outcome'] == 'nonzero_exit'
        assert latency['attempts'][0]['usage']['total_tokens'] == 36
        assert "turn_id" not in json.dumps(latency)
        metrics = latency.get("harness", {})
        assert metrics.get("command_outcomes", {}).get("nonzero_exit") == 1
        assert metrics["total_reported_tokens"] == 36 * len(latency["attempts"])
        assert metrics["reported_token_attempts"] == len(latency["attempts"])


@pytest.mark.skipif(os.environ.get("RUN_DOCKER_TESTS") != "1", reason="requires local sandbox image")
def test_real_validation_receipt_is_accepted_for_exact_edition_then_reviewed(tmp_path, docker_team):
    class Verify:
        receipt = None
        submitted = False
        reviewed = False
        checks = []

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p.get("review_request"):
                sub = p["review_request"]["submission"]
                self.reviewed = True
                self.evidence = sub['evidence']
                return tool("review_result", "review", {**decision(), "task_id": task, "submission_id": sub["id"]})
            if p['delivery']['purpose'] == 'task.assigned':
                last = messages[-1]
                if last['role'] == 'user':
                    # A zero exit alone is insufficient.
                    return tool("run_validation", "negative", {
                        "inputs": [{"version_id": version["version_id"]}],
                        "assertion_ids": ["loaded"], "command": emit(("loaded", False)),
                    })
                envelope = json.loads(last['content'])
                self.checks.append(envelope)
                value = envelope.get('result', {})
                if last.get("tool_call_id") == "negative":
                    return tool("run_validation", "positive", {
                        "inputs": [{"version_id": version["version_id"]}],
                        "assertion_ids": ["loaded"],
                        "command": "test \"$(cat result.txt)\" = checked && " + emit(("loaded", True)),
                    })
                if last.get("tool_call_id") == "positive":
                    self.receipt = value.get('verification_receipt_id')
                    if self.receipt:
                        return tool("prepare_delivery", "preflight",
                                    delivery_args(task, version, verification_receipt_ids=[self.receipt]))
                if last.get("tool_call_id") == "preflight" and value.get('ready'):
                    self.submitted = True
                    return tool("submit_with_evidence", "submit", value["submit_arguments"])
            return {"role": "assistant", "content": "Done"}

    model, sandbox = Verify(), docker_team
    with TestClient(service(tmp_path / 'app', model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.checks[0]["result"]["passed"] is False
        assert model.checks[1]["result"]["passed"] is True, model.checks
        assert model.receipt and model.submitted and model.reviewed, model.checks
        assert len(model.checks) == 3
        assert any('loaded' in item and version['version_id'] in item for item in model.evidence)
        assert ok(client.get(f"{base}/tasks/{task}", headers=auth(tokens[owner['member_id']])))["status"] == "accepted"
        outcomes = client.portal.call(lambda: [json.loads(r[0])['command_outcome'] for r in queue.db.execute(
            """SELECT payload FROM events WHERE type='tool.timing'
               AND json_extract(payload,'$.name')='run_validation' ORDER BY seq""")])
        assert outcomes == ['assertion_failed', 'passed']
        from test_goal_lifecycle import acceptance, lifecycle, terminate
        lead_token = tokens[lead["member_id"]]
        ok(acceptance(client, base, lead_token, goal, 1, [("交付", task)]))
        ok(terminate(client, base, lead_token, goal, 2, "completed", final_version_ids=[version["version_id"]]))
        terminal = lifecycle(client, base, OPERATOR, goal)["terminal"]
        assert terminal["frozen"].get("validation_summary") == {
            "checks": 1, "assertions": 1, "browser_checks": 0, "covered_versions": 1}
        assert model.receipt not in json.dumps(terminal)


def test_repeat_read_is_still_authorized_and_only_counted_in_its_visible_scope(tmp_path):
    class Read:
        reads = 0

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "task.assigned" and self.reads < 2:
                self.reads += 1
                return tool("read_artifact", str(self.reads), {"version_id": version["version_id"]})
            return {"role": "assistant", "content": "Noted"}

    model = Read()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        own = report(client, goal, tokens[owner["member_id"]])["latency"].get("harness", {})
        assert own.get("artifact_reads") == 2 and own["repeated_artifact_reads"] == 1
        assert own["repeated_read_ratio"] == 0.5
        outsider = report(client, goal, tokens[reviewer["member_id"]])["latency"]["harness"]
        assert outsider["artifact_reads"] == 0 and outsider["repeated_read_ratio"] is None
        assert version["version_id"] not in json.dumps(own)


def test_accepted_task_usage_counts_only_visible_formal_work(tmp_path):
    class Deliver:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            model_request_context.get()["record_attempt"]({
                "attempt": 1, "status": "success", "http_status": 200, "duration_ms": 12,
                "decision_remaining_ms": 123, "usage": {"total_tokens": 7}})
            if p["delivery"]["purpose"] == "task.assigned":
                return tool("submit_result", "submit", {**submission(version), "task_id": task})
            if p.get("review_request"):
                sub = p["review_request"]["submission"]
                return tool("review_result", "review", {**decision(), "task_id": task, "submission_id": sub["id"]})
            return {"role": "assistant", "content": "Noted"}

    with TestClient(service(tmp_path, Deliver(), Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)

        def usage(member):
            token = tokens[member["member_id"]]
            return report(client, goal, token)["latency"]["harness"]["accepted_task_usage"]

        run_until_idle(client, scheduler(client))
        for member in (owner, reviewer):
            assert usage(member) == [{
                "task_id": task, "model_decisions": 1, "model_attempts": 1,
                "reported_token_attempts": 1, "total_reported_tokens": 7}]
        # Coordination calls have no task charge. Do not return a hidden task
        # or its cost to other team members via an otherwise visible goal.
        assert usage(lead) == []
        stranger = next(token for mid, token in tokens.items()
                        if mid not in {m["member_id"] for m in (owner, reviewer, lead)})
        assert report(client, goal, stranger)["latency"]["harness"]["accepted_task_usage"] == []
