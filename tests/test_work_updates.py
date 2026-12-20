"""An addressed correction reaches the actual work even between retries."""

import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.context_window import _compact_delivery
from collaboration_runtime.work_updates import work_updates
from test_collaboration import OPERATOR, send, snapshot
from test_delegation import action, context, create, key, ok, terms
from test_goal_lifecycle import assignment, goal as register_goal
from test_harness_recovery import Sandbox, due, run_until_idle, scheduler, service
from test_scheduler import current_delivery, tool
from test_work_handoffs import rows


@pytest.mark.parametrize("flood", [None, "correction", "chat"])
def test_correction_and_coordination_reach_proposal_after_restart(tmp_path, flood):
    class Model:
        sent = False
        views = []
        chats = []

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            purpose = p["delivery"]["purpose"]
            names = {t["function"]["name"] for t in tools}
            if p["delivery"]["session_id"] == owner["session_id"]:
                if purpose == "delegation.proposal":
                    if not self.sent:
                        self.sent = True
                        return tool("send_message", "question", {
                            "goal_id": goal, "text": "Is this a duplicate?", "mentions": [lid]})
                    if p.get("work_updates"):
                        self.views.append((p, names))
                        return tool("confirm_proposal", "accept-revision", {
                            "request_id": key(), "proposal_id": pid, "expected_version": 1})
                elif purpose in ("message", "message.correction"):
                    self.chats.append((p, names))
            return {"role": "assistant", "content": "Noted"}

    model = Model()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        owner, lid = others[0], lead["member_id"]
        oid = owner["member_id"]
        pid = create(client, base, tokens[lid], goal, terms(oid, lid))["proposal_id"]
        ok(action(client, pid, tokens[lid], "confirm"))
        queue = scheduler(client)
        run_until_idle(client, queue)
        notice, = rows(client, queue, """SELECT w.turn_id,w.state FROM scheduled_turns s
            JOIN work_recovery w USING(turn_id) WHERE s.session_id=? AND purpose='delegation.proposal'""",
                       (owner["session_id"],))
        assert notice["state"] == "retrying"
        group = snapshot(client, base, OPERATOR)
        source = group["goals"][0]["source_message_id"]
        posted = next(m for m in group["messages"] if m["text"] == "Is this a duplicate?")
        if flood == "correction":
            for i in range(5):
                send(client, base, tokens[lid], request_id=key(), goal_id=goal, recipient_id=oid,
                     reply_to=posted["id"], text=f"Earlier correction {i}", kind="correction")
        correction = send(client, base, tokens[lid], request_id=key(), goal_id=goal, recipient_id=oid,
                          reply_to=posted["id"], text="Different revision, check the path.", kind="correction")
        send(client, base, tokens[lid], request_id=key(), goal_id=goal, mentions=[oid], text="Read version 1.")
        send(client, base, OPERATOR, request_id=key(), reply_to=source, mentions=[oid],
             text="Use the archive.", kind="supplement")
        if flood == "chat":
            for i in range(6):
                send(client, base, tokens[lid], request_id=key(), goal_id=goal,
                     mentions=[oid], text=f"Coordination {i}")
        send(client, base, tokens[lid], request_id=key(), recipient_id=oid, text="Unrelated private chat")
        send(client, base, tokens[lid], request_id=key(), mentions=[oid], text="Unscoped chat")
        send(client, base, tokens[lid], request_id=key(), goal_id=goal,
             recipient_id=others[1]["member_id"], text="Other person's message")
        unrelated = send(client, base, tokens[oid], request_id=key(), goal_id=goal,
                         mentions=[lid], text="A different discussion.")
        send(client, base, tokens[lid], request_id=key(), goal_id=goal, recipient_id=oid,
             reply_to=unrelated["message_id"], text="Correction to another thread", kind="correction")
        other_goal = register_goal(client, base, tokens[lid], assignment(client, base, "Next assignment"))
        send(client, base, tokens[lid], request_id=key(), goal_id=other_goal["goal_id"],
             mentions=[oid], text="Another assignment")

        def projected(member):
            actor = client.app.state.auth.member(member["session_id"])
            return work_updates(client.app.state.collaboration, actor, notice["turn_id"])

        assert not client.portal.call(projected, others[1])
        pending = client.portal.call(projected, owner)["work_updates"]
        assert len(pending) == (6 if flood else 3)
        assert {"Different revision, check the path.", "Use the archive.",
                "Coordination 5" if flood == "chat" else "Read version 1."} <= {m["text"] for m in pending}

    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue = scheduler(client)
        due(client, queue)
        run_until_idle(client, queue)
        assert model.views, "The pending proposal never saw the correction"
        view, names = model.views[0]
        assert "confirm_proposal" in names and view["proposal"]["id"] == pid
        updates = view["work_updates"]
        assert updates == pending
        update = next(m for m in updates if m["id"] == correction["message_id"])
        assert update["private"] and update["sender_id"] == lid
        if not flood:
            assert [m["text"] for m in updates] == [
                "Different revision, check the path.", "Read version 1.", "Use the archive."]
        compact = _compact_delivery({"role": "user", "content": json.dumps(view)})
        assert json.loads(compact["content"])["work_updates"] == updates
        omitted = {None: 0, "correction": 2, "chat": 3}[flood]
        assert view.get("work_updates_omitted", 0) == omitted
        assert json.loads(compact["content"]).get("work_updates_omitted", 0) == omitted
        assert any(p["message"]["id"] == correction["message_id"] for p, _ in model.chats)
        assert all("work_updates" not in p and "confirm_proposal" not in tools for p, tools in model.chats
                   if p["message"]["kind"] in ("chat", "correction"))
        confirmations = rows(client, queue, """SELECT turn_id FROM execution_receipts
            WHERE name='confirm_proposal' AND json_extract(result,'$.ok')=1""")
        assert confirmations == [{"turn_id": notice["turn_id"]}]
