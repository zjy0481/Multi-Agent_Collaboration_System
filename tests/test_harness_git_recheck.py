"""A Git rework must follow the current replacement decision and its dependencies."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.git_approvals import GitApprovals
from collaboration_runtime.github_executor import TASK_BRANCH_PREFIX
from test_collaboration import OPERATOR, auth, bootstrap
from test_delegation import context, ok, terms
from test_delivery_priority import scheduler
from test_git_approvals import FileSandbox, action, approvals, decision_payload
from test_harness_git_scope import LocalExecutor
from test_harness_recovery import run_until_idle
from test_scheduler import current_delivery, tool
from test_task_results import decision, publish, register, review, submission, submit


class ReworkGit:
    task = None

    def __init__(self):
        self.results = []
        self.recheck = None
        self.receipts = {}

    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        purpose = payload["delivery"]["purpose"]
        if purpose == "git.result":
            self.results.append(payload)
        if purpose != "task.needs_recheck" or payload.get("task", {}).get("id") != self.task:
            return {"role": "assistant", "content": "Noted"}
        if payload.get("recheck", {}).get("action") != "replace_result":
            return {"role": "assistant", "content": "Noted"}
        self.recheck = payload
        for message in messages:
            if message.get("role") == "tool":
                self.receipts[message["tool_call_id"]] = json.loads(message["content"])
        if "prepare" not in self.receipts:
            return tool("prepare_git_branch", "prepare", {})
        if not self.receipts["prepare"]["ok"]:
            return {"role": "assistant", "content": "Branch denied"}
        if "commit" not in self.receipts:
            return tool("create_git_commit", "commit", {"paths": ["demo.txt"], "message": "rework"})
        if not self.receipts["commit"]["ok"]:
            return {"role": "assistant", "content": "Commit denied"}
        return tool("request_push", "push", {"request_id": "rework-push", "sha": self.receipts["commit"]["result"]["sha"]})


@pytest.mark.parametrize("change", ["unchanged", "dependency_before_decision", "dependency_before_push", "continuation"])
def test_returned_recheck_owner_can_prepare_commit_and_request_bound_push(tmp_path, monkeypatch, change):
    async def idle(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(GitApprovals, "run", idle)
    monkeypatch.setattr("collaboration_runtime.api.read_llm_config", lambda: {})
    model, executor = ReworkGit(), LocalExecutor()
    app = create_app(model=model, sandbox=FileSandbox(), search=object(), state_dir=tmp_path / "state",
                     bootstrap=bootstrap, operator_token=OPERATOR, schedule=False, git_executor=executor)
    with TestClient(app) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = [member["member_id"] for member in (lead, owner, reviewer)]
        upstream = register(client, base, lid, tokens, goal, terms(oid, rid))
        upstream_endpoint = f"{base}/tasks/{upstream}"

        def accept_input(revision):
            version = publish(client, base, owner, [lead, reviewer], f"input {revision}".encode())
            sent = ok(submit(client, upstream_endpoint, tokens[oid], submission(version, revision)))
            ok(review(client, upstream_endpoint, tokens[rid], sent["submission_id"], decision(revision=revision)))
            return version["version_id"]

        def revise_input(revision):
            register(client, base, lid, tokens, goal, terms(oid, rid, deliverables=[f"input {revision}"]),
                     task_id=upstream, base_revision=revision - 1)

        accept_input(1)
        downstream = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[upstream]))
        endpoint = f"{base}/tasks/{downstream}"
        output = publish(client, base, owner, [lead, reviewer], b"candidate")
        sent = ok(submit(client, endpoint, tokens[oid], submission(output)))
        revise_input(2)
        returned = ok(review(client, endpoint, tokens[rid], sent["submission_id"], decision("returned")))
        current_input = accept_input(2)
        assert ok(client.get(endpoint, headers=auth(tokens[oid])))["status"] == "needs_recheck"
        model.task = downstream
        queue = scheduler(client)
        run_until_idle(client, queue)

        assert model.recheck is not None
        expected_recheck = {"action": "replace_result", "dependency_outputs": {upstream: [current_input]}}
        assert model.recheck["recheck"] == expected_recheck
        assert model.receipts["prepare"]["ok"], model.receipts
        assert model.receipts["commit"]["ok"], model.receipts
        approval, = approvals(client, base)
        expected_target = ("demo", TASK_BRANCH_PREFIX + downstream)
        assert executor.prepares == [(owner["session_id"], *expected_target)]
        assert len(executor.commits) == 1 and executor.commits[0][:3] == (owner["session_id"], *expected_target)
        assert executor.pushes == []
        git = queue.runtime.git_approvals
        scope = client.portal.call(lambda: json.loads(git._action(approval["action_id"])["work_scope"]))
        assert scope["task_id"] == downstream and scope["revision"] == 1 and scope["phase"] == "needs_recheck"
        assert scope["submission_id"] == sent["submission_id"] and scope["review_id"] == returned["review_id"]
        assert scope["dependencies"] == git.chat._digest({upstream: [current_input]})

        if change == "dependency_before_decision":
            revise_input(3)
            accept_input(3)
        response = client.post(f"/v1/approvals/{approval['approval_id']}/decision", headers=auth(OPERATOR),
                               json=decision_payload(approval, "approve", "rework-decision"))
        if change == "dependency_before_decision":
            assert response.status_code == 409, response.text
        else:
            assert response.is_success, response.text
            if change == "dependency_before_push":
                revise_input(3)
                accept_input(3)

            async def process():
                await git._process(git._action(approval["action_id"]), observe=False)

            client.portal.call(process)

        record = action(client, base, tokens[oid], approval["action_id"])
        if change.startswith("dependency_"):
            assert ok(client.get(endpoint, headers=auth(tokens[oid])))["status"] == "needs_recheck"
            assert record["status"] == "superseded" and executor.pushes == []
            return
        assert record["status"] == "succeeded"
        assert executor.pushes == [(owner["session_id"], *expected_target, approval["sha"])]
        if change == "continuation":
            run_until_idle(client, queue)
            resumed, = model.results
            assert resumed["work_purpose"] == "task.needs_recheck"
            assert resumed["task"]["id"] == downstream and resumed["task"]["revision"] == 1
            assert resumed["recheck"] == expected_recheck
