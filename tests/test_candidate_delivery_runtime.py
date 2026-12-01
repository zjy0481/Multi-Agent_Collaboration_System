"""Run a guided handoff through the real delegation tools, receipts, and reviewer."""
import asyncio
import json
import threading

from fastapi.testclient import TestClient

from test_collaboration import OPERATOR, auth, events, setup_team
from test_delegation import action, confirm_all, context, create, key, ok, terms
from test_scheduler import Sandbox, application, current_delivery, tool, wait_until


def test_candidate_request_preserves_current_batch_and_uses_published_versions(tmp_path):
    previews_ready = threading.Event()
    allow_submission = threading.Event()
    published_versions = {}

    class GateSandbox(Sandbox):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def run(self, workspace_id, command, **kwargs):
            if command == "first":
                self.entered.set()
                assert self.release.wait(8)
            result = super().run(workspace_id, command, **kwargs)
            return {**result, "stdout": f"check {command}: passed"}

        def read_bytes(self, workspace_id, path):
            return path.encode()

    class Model:
        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            delivery = payload["delivery"]
            last = messages[-1]
            if delivery["purpose"] == "task.assigned" and delivery["session_id"] == owner["session_id"]:
                if last["role"] == "user":
                    response = tool("run_command", "first", {"command": "first"})
                    response["tool_calls"] += tool("run_command", "second", {"command": "second"})["tool_calls"]
                    return response
            if delivery["purpose"] == "task.delivery_requested":
                request = payload["candidate_delivery"]
                assert request["task_id"] == task and request["revision"] == 1
                if last["role"] == "user":
                    assert "run_command" not in {item["function"]["name"] for item in tools}
                    assert [command for _, command in sandbox.commands] == ["first", "second"]
                    assert request["earlier_check_receipts"] == [
                        {"call_id": command, "exit_code": 0, "timed_out": False,
                         "stdout_excerpt": f"check {command}: passed"}
                        for command in ("first", "second")
                    ]
                    response = tool("run_command", "not-allowed", {"command": "unexpected"})
                    response["tool_calls"] += tool("publish_artifact", "wrong-readers", {
                        "path": "draft.md", "reader_session_ids": [reviewer["session_id"], extras["session_id"]],
                    })["tool_calls"]
                    for path in ("draft.md", "check.txt"):
                        response["tool_calls"] += tool("publish_artifact", path, {
                            "path": path, "reader_session_ids": [reviewer["session_id"]],
                            "share_with_operator": path == "draft.md",
                        })["tool_calls"]
                    return response
                denied, wrong_readers, *publications = [json.loads(item["content"]) for item in messages[-4:]]
                assert not denied["ok"]
                assert not wrong_readers["ok"]
                allowed = json.dumps([reviewer["session_id"], lead["session_id"]])
                assert f"Use reader_session_ids: {allowed}" in wrong_readers["error"]
                assert publications[-1]["next_action"]["arguments"] == {
                    "task_id": task, "expected_revision": 1,
                    "version_ids": [item["result"]["version_id"] for item in reversed(publications)],
                }
                published_versions.update((item["result"]["source_path"], item["result"]) for item in publications)
                previews_ready.set()
                assert await asyncio.to_thread(allow_submission.wait, 8)
                args = {"task_id": task, "request_id": key(), "expected_revision": 1,
                        "version_ids": [result["result"]["version_id"] for result in publications],
                        "evidence": ["Read the representative check output"]}
                response = tool("submit_result", "wrong-task", {**args, "task_id": "1" * 32})
                response["tool_calls"] += tool("submit_result", "submit", args)["tool_calls"]
                return response
            if payload.get("review_request") and last["role"] == "user":
                submission = payload["review_request"]["submission"]
                return tool("review_result", "decision", {
                    "request_id": key(), "task_id": task, "expected_revision": 1,
                    "submission_id": submission["id"], "decision": "approved",
                    "findings": [{"criterion": 1, "met": True, "evidence": "Read both published files"}],
                })
            return {"role": "assistant", "content": "Completed the current turn."}

    sandbox = GateSandbox()
    with TestClient(application(tmp_path, Model(), sandbox)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, extras = others[:3]
        token = tokens[lead["member_id"]]
        proposal = create(client, base, token, goal, terms(owner["member_id"], reviewer["member_id"]))
        confirm_all(client, proposal["proposal_id"], tokens)
        task = ok(action(client, proposal["proposal_id"], token, "assign"))["task_id"]
        endpoint = f"{base}/tasks/{task}/delivery-requests"
        try:
            assert sandbox.entered.wait(8)
            operator_cursor = ok(client.get(f"{base}/snapshot", headers=auth(OPERATOR)))["cursor"]
            outsider_token = tokens[extras["member_id"]]
            outsider_cursor = ok(client.get(f"{base}/snapshot", headers=auth(outsider_token)))["cursor"]
            requested = ok(client.post(endpoint, headers=auth(OPERATOR), json={
                "request_id": key(), "expected_revision": 1, "paths": ["draft.md", "check.txt"],
            }))
            assert requested["status"] == "queued"
        finally:
            sandbox.release.set()

        try:
            assert previews_ready.wait(8)
            shared = published_versions["draft.md"]
            internal = published_versions["check.txt"]
            assert shared["shared_with_operator"] and not internal.get("shared_with_operator")
            headers = auth(OPERATOR)
            snapshot = ok(client.get(f"{base}/snapshot", headers=headers))
            active = next(item for item in snapshot["goals"] if item["id"] == goal)
            assert active["status"] == "active" and active["terminal"] is None
            [preview] = active["candidate_previews"]
            assert preview["version_id"] == shared["version_id"]
            assert client.get(preview["download_url"], headers=headers).content == b"draft.md"
            assert client.get(preview["download_url"], headers=auth(outsider_token)).status_code == 404
            internal_url = f"/v1/artifacts/{internal['artifact_id']}/versions/{internal['version']}"
            assert client.get(internal_url, headers=headers).status_code == 404
            [published_goal] = [data["goal"] for kind, data, _ in events(
                client, base, OPERATOR, after=operator_cursor,
            ) if kind == "goal.preview_published"]
            assert published_goal["candidate_previews"] == [preview]
            assert all(kind != "goal.preview_published"
                       for kind, _, _ in events(client, base, outsider_token, after=outsider_cursor))
            [current] = ok(client.get(f"{base}/delivery-requests", headers=headers))["tasks"]
            assert current["request"]["status"] == "running" and "submission_id" not in current["request"]
        finally:
            allow_submission.set()

        def approved():
            candidates = ok(client.get(f"{base}/delivery-requests", headers=auth(OPERATOR)))["tasks"]
            request = next(item["request"] for item in candidates if item["id"] == task)
            return request if request["status"] == "approved" else None

        receipt = wait_until(approved)
        assert receipt["id"] == requested["id"]
        assert receipt["submission_id"] and receipt["review_id"]
        assert [command for _, command in sandbox.commands] == ["first", "second"]


def test_operator_preview_requires_an_active_scheduled_goal(tmp_path):
    class FilesSandbox(Sandbox):
        def read_bytes(self, workspace_id, path):
            return b"unshared"

    class Model:
        async def complete(self, messages, tools):
            return {"role": "assistant", "content": "Nothing to do."}

    with TestClient(application(tmp_path, Model(), FilesSandbox())) as client:
        _, lead, _, _, _ = context(client)
        workspace = client.app.state.workspace
        result = client.portal.call(workspace.execute, lead["session_id"], "publish_artifact", json.dumps({
            "path": "draft.md", "reader_session_ids": [], "share_with_operator": True,
        }))
        assert not result["ok"] and "goal scope" in result["error"]
        rows = client.portal.call(workspace.execute, lead["session_id"], "list_artifacts", "{}")
        assert rows["ok"] and not rows["result"]


def test_assignment_lead_can_replay_preview_without_sharing_an_internal_revision(tmp_path):
    replayed_versions = []

    class FilesSandbox(Sandbox):
        def read_bytes(self, workspace_id, path):
            return b"first useful draft"

    class Model:
        async def complete(self, messages, tools):
            message = current_delivery(messages)["message"]
            if messages[-1]["role"] == "user":
                result = tool("register_goal", "goal", {"request_id": key(), "source_message_id": message["id"]})
                result["tool_calls"] += tool("publish_artifact", "share-v1", {
                    "path": "draft.md", "reader_session_ids": [], "share_with_operator": True,
                })["tool_calls"]
                return result
            last = json.loads(messages[-1]["content"])
            if messages[-1].get("tool_call_id") == "share-v1":
                replayed_versions.append(last["result"]["version_id"])
                return tool("publish_artifact", "replay-v1", {
                    "path": "draft.md", "reader_session_ids": [], "artifact_id": last["result"]["artifact_id"],
                    "share_with_operator": True,
                })
            if messages[-1].get("tool_call_id") == "replay-v1":
                replayed_versions.append(last["result"]["version_id"])
                return tool("publish_artifact", "internal-v2", {
                    "path": "draft.md", "reader_session_ids": [], "artifact_id": last["result"]["artifact_id"],
                })
            return {"role": "assistant", "content": "The draft is available."}

    with TestClient(application(tmp_path, Model(), FilesSandbox())) as client:
        base, lead, _, _ = setup_team(client)
        headers = auth(OPERATOR)
        cursor = ok(client.get(f"{base}/snapshot", headers=headers))["cursor"]
        ok(client.post(f"{base}/messages", headers=headers, json={
            "request_id": key(), "kind": "assignment", "text": "Provide an early visible draft.",
        }))

        def both_versions():
            rows = client.portal.call(client.app.state.workspace.execute, lead["session_id"], "list_artifacts", "{}")
            return rows["result"] if len(rows["result"]) == 2 else None

        variants = wait_until(both_versions)
        [goal] = ok(client.get(f"{base}/snapshot", headers=headers))["goals"]
        [preview] = goal["candidate_previews"]
        assert replayed_versions == [preview["version_id"], preview["version_id"]]
        assert preview["version"] == 1
        assert client.get(preview["download_url"], headers=headers).content == b"first useful draft"
        assert sorted(v["version"] for v in variants) == [1, 2]
        assert client.get(preview["download_url"].rsplit("/", 1)[0] + "/2", headers=headers).status_code == 404
        assert [kind for kind, _, _ in events(client, base, OPERATOR, after=cursor)
                if kind == "goal.preview_published"] == ["goal.preview_published"]
        assert not ok(client.get(f"{base}/delivery-requests", headers=headers))["tasks"]
