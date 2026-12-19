"""Formal work releases the scheduler at a durable checkpoint."""
import json

from fastapi.testclient import TestClient

from test_collaboration import OPERATOR, app, auth, send
from test_delegation import context
from test_delivery_priority import run_one, scheduler
from test_scheduler import current_delivery, tool
from test_workspace import MemorySandbox


def test_each_window_yields_without_replaying_publication(tmp_path):
    class Calls:
        count = 0

        async def complete(self, messages, tools):
            self.count += 1
            if self.count == 1:
                return tool("publish_artifact", "publish", {"path": "result.txt", "reader_session_ids": []})
            return tool("list_artifacts", "list", {})

    with TestClient(app(tmp_path)) as client:
        base, lead, _, tokens, _ = context(client)
        workspace = client.app.state.workspace
        workspace.sandbox = MemorySandbox()
        workspace.sandbox.prepare(client.portal.call(workspace.actor, lead["session_id"]).workspace_id)
        created = client.portal.call(workspace.execute, lead["session_id"], "create_file",
                                     json.dumps({"path": "result.txt", "content": "finished"}))
        assert created["ok"]
        queue = scheduler(client)
        queue.runtime.max_steps = 1
        queue.runtime.model = Calls()
        tid = client.portal.call(run_one, queue)
        first = client.get(f"/v1/sessions/{lead['session_id']}/turns/{tid}", headers=auth(tokens[lead["member_id"]])).json()
        assert first["status"] == "yielded" and not first["error"]
        activity = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()
        member = next(m for m in activity["members"] if m["id"] == lead["member_id"])
        assert member["status"] == "queued"
        assert next(iter(activity["workflow"].values()))["status"] == "queued"
        for _ in range(4):
            assert client.portal.call(run_one, queue) == tid
        last = client.portal.call(queue.runtime.get_turn, lead["session_id"], tid)
        assert last["status"] == "yielded" and "budget" not in last
        assert client.portal.call(lambda: queue.db.execute(
            "SELECT count(*) FROM events WHERE turn_id=? AND type='work.checkpoint'", (tid,)).fetchone()[0]) == 5
        assert client.portal.call(lambda: queue.db.execute(
            "SELECT count(*) FROM execution_receipts WHERE turn_id=? AND state='completed'", (tid,)).fetchone()[0]) == 5
        assert client.portal.call(lambda: queue.db.execute("SELECT count(*) FROM artifact_versions").fetchone()[0]) == 1


def test_pending_chat_gets_the_next_slot_but_later_chat_waits_one_window(tmp_path):
    class Calls:
        def __init__(self):
            self.messages = []

        async def complete(self, messages, tools):
            message = current_delivery(messages)["message"]
            self.messages.append(message["id"])
            if message["kind"] == "assignment":
                return tool("list_artifacts", str(len(self.messages)), {})
            return {"role": "assistant", "content": "Noted"}

    with TestClient(app(tmp_path)) as client:
        base, lead, _, _, goal = context(client)
        queue = scheduler(client)
        queue.runtime.max_steps = 1
        model = queue.runtime.model = Calls()

        def chat(text):
            return send(client, base, OPERATOR, request_id=text, text=text, goal_id=goal,
                        recipient_id=lead["member_id"])["message_id"]

        first = chat("earlier")
        original = client.portal.call(run_one, queue)
        later = chat("later")
        assert client.portal.call(run_one, queue) != original
        assert client.portal.call(run_one, queue) == original
        assert client.portal.call(run_one, queue) != original
        assert model.messages == [model.messages[0], first, model.messages[0], later]
