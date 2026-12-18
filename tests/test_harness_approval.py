"""A previous approval must never authorize a different revision or a second push."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.git_approvals import GitApprovals
from test_collaboration import OPERATOR, auth, bootstrap
from test_delegation import terms
from test_delivery_priority import scheduler
from test_git_approvals import (FileSandbox, action, approvals, decision_payload, prepare_target, read_ref)
from test_harness_recovery import build, run_until_idle
from test_scheduler import current_delivery, tool
from test_task_results import register


class TaskPush:
    def __init__(self):
        self.results = []

    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        purpose = payload["delivery"]["purpose"]
        if purpose == "git.result":
            self.results.append(payload)
        if purpose == "task.assigned":
            commit = next((m for m in messages if m.get("tool_call_id") == "commit"), None)
            if not commit:
                return tool("create_git_commit", "commit", {
                    "repository": "demo", "ref": "refs/heads/main", "paths": ["demo.txt"], "message": "requested work"})
            receipt = json.loads(commit["content"])
            assert receipt["ok"], receipt
            return tool("request_push", "push", {
                "request_id": "first", "repository": "demo", "ref": "refs/heads/main", "sha": receipt["result"]["sha"]})
        return {"role": "assistant", "content": "Recorded"}


@pytest.mark.parametrize("change", ["before_decision", "before_push", "unchanged"])
def test_git_approval_rechecks_original_task_and_restores_its_context(tmp_path, monkeypatch, change):
    async def idle(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(GitApprovals, "run", idle)
    monkeypatch.setattr("collaboration_runtime.api.read_llm_config", lambda: {})
    repo = prepare_target(tmp_path)
    model = TaskPush()
    app = create_app(model=model, sandbox=FileSandbox(), search=object(), state_dir=tmp_path / "state", bootstrap=bootstrap,
                     operator_token=OPERATOR, schedule=False, git_targets_dir=tmp_path / "targets")
    with TestClient(app) as client:
        base, lead, owner, reviewer, tokens, goal, task, _ = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        approval, = approvals(client, base)
        endpoint = f"/v1/approvals/{approval['approval_id']}/decision"

        def revise():
            register(client, base, lead["member_id"], tokens, goal,
                     terms(owner["member_id"], reviewer["member_id"]), task_id=task, base_revision=1)

        if change == "before_decision":
            revise()
        response = client.post(endpoint, headers=auth(OPERATOR), json=decision_payload(approval, "approve", "go"))
        if change == "before_decision":
            assert response.status_code == 409
        else:
            assert response.is_success, response.text
            if change == "before_push":
                revise()

            async def process():
                git = queue.runtime.git_approvals
                await git._process(git._action(approval["action_id"]), observe=False)
            client.portal.call(process)

        assert not approvals(client, base)
        current = action(client, base, tokens[owner["member_id"]], approval["action_id"])
        if change == "unchanged":
            assert current["status"] == "succeeded" and read_ref(repo) == approval["sha"]
            run_until_idle(client, queue)
            resumed, = model.results
            assert resumed.get("work_purpose") == "task.assigned"
            assert resumed["task"]["id"] == task and resumed["task"]["revision"] == 1
        else:
            assert current["status"] == "superseded" and read_ref(repo) is None
            run_until_idle(client, queue)
            assert not model.results
