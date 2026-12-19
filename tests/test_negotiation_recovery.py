"""The whole negotiation has a bounded lifetime, including answers and counteroffers."""
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import ModelUnavailable
from test_chat_handoff import claim, finish
from test_collaboration import OPERATOR, send, snapshot
from test_delegation import action, context, create, key, ok, terms
from test_delivery_priority import scheduler
from test_harness_recovery import service
from test_scheduler import Sandbox, current_delivery, tool
from test_work_handoffs import age_exhaustion, rows, sweep


@pytest.mark.parametrize("counter", [False, True])
@pytest.mark.parametrize("claimed_before_upgrade", [None, "confirm", "text", "timeout", "tools"])
def test_proposal_answer_restores_the_exact_participant_and_version_across_restart(
        tmp_path, counter, claimed_before_upgrade):
    answered = []
    asked = []

    class Member:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            proposal = p.get("proposal")
            if not proposal or proposal["version"] != version or p["delivery"]["session_id"] != owner["session_id"]:
                return {"role": "assistant", "content": "OK"}
            if (p.get("answers") and messages[-1]["role"] == "tool"
                    and messages[-1]["tool_call_id"] != "old-read"):
                receipt = json.loads(messages[-1]["content"]).get("result", {})
                if receipt.get("proposal_action") == "assign_task":
                    return tool("assign_task", "dispatch", {"request_id": key(), "proposal_id": pid,
                                                             "expected_version": version})
                return {"role": "assistant", "content": "OK"}
            if p.get("answers"):
                answered.append((p, {t["function"]["name"] for t in tools}))
                if claimed_before_upgrade == "timeout":
                    raise ModelUnavailable("model request timed out")
                if claimed_before_upgrade == "text" and len(answered) == 1:
                    return {"role": "assistant", "content": "I agree"}
                return tool("confirm_proposal", "confirm", {"request_id": key(), "proposal_id": pid,
                                                              "expected_version": version})
            if not asked:
                asked.append(p)
                return tool("ask_human", "ask", {"source_message_id": proposal["source_message_id"],
                                                 "text": "这个范围可以吗？"})
            return {"role": "assistant", "content": "OK"}

    with TestClient(service(tmp_path, Member(), Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        owner, lid = others[0], lead["member_id"]
        value = terms(owner["member_id"], lid)
        pid = create(client, base, tokens[lid], goal, value)["proposal_id"]
        version = 2 if counter else 1
        if counter:
            ok(action(client, pid, tokens[owner["member_id"]], "counter",
                      terms={**value, "deliverables": ["smaller change"]}))
        ok(action(client, pid, tokens[lid], "confirm", version))
        sweep(client, scheduler(client))
        question, = snapshot(client, base, OPERATOR)["questions"]
        assert question["asker_id"] == owner["member_id"]
        if claimed_before_upgrade:
            send(client, base, OPERATOR, request_id=key(), reply_to=question["question_id"], text="可以")
            queue = scheduler(client)

            def legacy_checkpoint():
                session, turn, *_ = queue._claim_one()
                journal = queue.runtime.journal
                cp = journal.checkpoint(turn)
                payload = json.loads(cp["history"][0]["content"])
                assert session == owner["session_id"] and payload["delivery"]["purpose"] == "clarification.resume"
                for field in ("proposal", "proposal_action", "work_event_id", "work_message_id", "work_purpose"):
                    payload.pop(field, None)
                payload["assignment_observer"] = True
                cp["history"][0]["content"] = json.dumps(payload)
                with queue.db:
                    # An observer in the old release had no recovery row or inherited budget.
                    queue.db.execute("DELETE FROM work_recovery WHERE turn_id=?", (turn,))
                    queue.db.execute("UPDATE work_recovery SET attempts=1 WHERE session_id=? AND "
                                     "json_extract(action_key,'$[1]')='confirm'", (session,))
                    if claimed_before_upgrade == "tools":
                        queue.db.execute("""UPDATE execution_checkpoints SET step=6 WHERE turn_id IN
                            (SELECT turn_id FROM work_recovery WHERE session_id=? AND
                            json_extract(action_key,'$[1]')='confirm')""", (session,))
                        call = tool("list_participants", "old-read", {})
                        cp["history"].append(call)
                        assert journal.advance(turn, cp["generation"], 1, "tools", cp["history"])
                        assert journal.start_tool(turn, cp["generation"], 1, 0, "old-read", "list_participants", "{}")
                        assert journal.complete_tool(turn, cp["generation"], 1, 0, {"ok": True, "result": []})
                    else:
                        assert journal.advance(turn, cp["generation"], 0, cp["phase"], cp["history"])
                return turn

            turn = client.portal.call(legacy_checkpoint)
    with TestClient(service(tmp_path, Member(), Sandbox())) as client:
        if not claimed_before_upgrade:
            send(client, base, OPERATOR, request_id=key(), reply_to=question["question_id"], text="可以")
        queue = scheduler(client)
        sweep(client, queue)
        # A historical retry before the successful question is not one of the
        # consecutive failures while processing this answer.
        assert len(answered) == {"text": 2, "timeout": 3}.get(claimed_before_upgrade, 1)
        payload, tools = answered[0]
        assert payload["proposal"]["id"] == pid and payload["work_purpose"] == "delegation.proposal"
        assert "confirm_proposal" in tools and "run_command" not in tools
        if claimed_before_upgrade:
            recovery, = rows(client, queue, "SELECT * FROM work_recovery WHERE turn_id=?", (turn,))
            assert json.loads(recovery["action_key"]) == [owner["session_id"], "confirm", pid, version]
            assert recovery["attempts"] == len(answered)
            if claimed_before_upgrade == "tools":
                calls = rows(client, queue, "SELECT call_id,step FROM execution_receipts WHERE turn_id=? ORDER BY step",
                             (turn,))
                assert calls[:2] == [{"call_id": "old-read", "step": 1}, {"call_id": "confirm", "step": 8}]
            if claimed_before_upgrade == "timeout":
                assert recovery["reason"] == "exhausted"
                assert rows(client, queue, "SELECT failure_count FROM work_recovery_budget WHERE action_key=?",
                            (recovery["action_key"],)) == [{"failure_count": 3}]
                age_exhaustion(client, queue)
                sweep(client, queue)
                assert rows(client, queue, "SELECT outcome FROM goal_terminal_facts") == [{"outcome": "failed"}]
                return
        current, = rows(client, queue, "SELECT data FROM delegation_versions WHERE proposal_id=? AND version=?", (pid, version))
        assert owner["member_id"] in json.loads(current["data"])["confirmation_ids"]


@pytest.mark.parametrize("phase", ["model", "tools", "started", "elsewhere"])
@pytest.mark.parametrize("legacy_answer", [False, True])
def test_only_own_dispatch_receipt_is_consumed_after_restart(tmp_path, phase, legacy_answer):
    consumed = []

    class Member:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if (p.get("proposal", {}).get("id") == pid and p["delivery"]["session_id"] == lead["session_id"]):
                consumed.append(messages[-1])
            return {"role": "assistant", "content": "OK"}

    with TestClient(service(tmp_path, Member(), Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        lid, owner = lead["member_id"], others[0]["member_id"]
        pid = create(client, base, tokens[lid], goal, terms(owner, lid))["proposal_id"]
        ok(action(client, pid, tokens[lid], "confirm"))
        ok(action(client, pid, tokens[owner], "confirm"))
        queue = scheduler(client)
        notice, = rows(client, queue, """SELECT event_id FROM message_deliveries
                        WHERE purpose='delegation.proposal' AND session_id=?""", (lead["session_id"],))
        turn, payload = client.portal.call(claim, client, notice, lead, "delegation.proposal")
        assert payload["proposal_action"] == "assign_task"
        if legacy_answer:
            def ask_before_dispatch():
                chat = client.app.state.collaboration
                recovery, journal = queue.runtime.recovery, queue.runtime.journal
                with queue.db:
                    intent = recovery.prepare(payload["delivery"], payload, chat.auth.member(lead["session_id"]))
                    recovery.claim(intent, turn, payload)
                    assert journal.advance(turn, 1, 4, "model", journal.checkpoint(turn)["history"])
                    queue.db.execute("UPDATE work_recovery SET attempts=1 WHERE turn_id=?", (turn,))
                result = chat.execute_tool(lead["session_id"], "ask_human", json.dumps({
                    "request_id": key(), "source_message_id": payload["proposal"]["source_message_id"],
                    "text": "现在派工吗？"}), work_message_id=payload["message"]["id"], work_turn_id=turn)
                with queue.db:
                    recovery.finished(turn, "waiting_human")
                return result

            question = client.portal.call(ask_before_dispatch)
            assert question["ok"], question
            client.portal.call(finish, client, turn, None, "waiting_human")
            answer = send(client, base, OPERATOR, request_id=key(), text="现在派工",
                          reply_to=question["result"]["question"]["question_id"])
            turn, payload = client.portal.call(claim, client, answer, lead, "clarification.resume")
            assert payload["work_purpose"] == "delegation.proposal"
        args = {"request_id": key(), "proposal_id": pid, "expected_version": 1}

        def checkpoint_dispatch():
            chat, journal = client.app.state.collaboration, queue.runtime.journal
            cp = journal.checkpoint(turn)
            if legacy_answer:
                for field in ("proposal", "proposal_action", "work_event_id", "work_message_id", "work_purpose"):
                    payload.pop(field, None)
                cp["history"][0]["content"] = json.dumps(payload)
            cp["history"].append(tool("assign_task", "dispatch", args))
            raw = json.dumps(args)
            with queue.db:
                assert journal.advance(turn, 1, 1, "tools", cp["history"])
                if phase != "elsewhere":
                    assert journal.start_tool(turn, 1, 1, 0, "dispatch", "assign_task", raw)
            body = raw if phase != "elsewhere" else json.dumps({**args, "request_id": key()})
            result = chat.execute_tool(lead["session_id"], "assign_task", body)
            assert result["ok"], result
            with queue.db:
                if phase in {"model", "tools"}:
                    assert journal.complete_tool(turn, 1, 1, 0, result)
                if phase == "model":
                    cp["history"].append({"role": "tool", "tool_call_id": "dispatch", "content": json.dumps(result)})
                    assert journal.advance(turn, 1, 1, "model", cp["history"])
            return result

        result = client.portal.call(checkpoint_dispatch)
    with TestClient(service(tmp_path, Member(), Sandbox())) as client:
        queue = scheduler(client)
        sweep(client, queue)
        assert len(rows(client, queue, "SELECT * FROM delegation_tasks")) == 1
        assert rows(client, queue, "SELECT status FROM turns WHERE id=?", (turn,)) == [{"status": "completed"}]
        if phase == "elsewhere":
            assert not consumed
        else:
            message, = consumed
            assert message["tool_call_id"] == "dispatch" and json.loads(message["content"]) == result
            if legacy_answer:
                record, = rows(client, queue, "SELECT action_key, attempts FROM work_recovery WHERE turn_id=?", (turn,))
                assert json.loads(record["action_key"]) == [lead["session_id"], "dispatch", pid, 1]
                assert record["attempts"] == 1
                assert client.portal.call(queue.runtime.journal.checkpoint, turn)["step"] == 6


def test_repaired_proposal_cannot_ask_after_counter_during_the_model_call(tmp_path):
    counters = []

    class Member:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if (not counters and p.get("proposal", {}).get("version") == 1
                    and p["message"]["kind"] == "assignment" and p["delivery"]["session_id"] == lead["session_id"]):
                # An ordinary peer submits a revised offer while this decision is in flight.
                counters.append(client.app.state.collaboration.execute_tool(owner["session_id"], "counter_proposal",
                    json.dumps({"request_id": key(), "proposal_id": pid, "expected_version": 1,
                                "terms": {**value, "deliverables": ["new scope"]}})))
                return tool("ask_human", "obsolete", {"source_message_id": p["message"]["id"],
                                                       "text": "旧范围可以吗？"})
            return {"role": "assistant", "content": "OK"}

    with TestClient(service(tmp_path, Member(), Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        owner, lid = others[0], lead["member_id"]
        value = terms(owner["member_id"], lid)
        pid = create(client, base, tokens[lid], goal, value)["proposal_id"]
        queue = scheduler(client)
        sweep(client, queue, rounds=4)
        assert len(counters) == 1 and counters[0]["ok"], counters
        assert not snapshot(client, base, OPERATOR)["questions"]
        assert rows(client, queue, "SELECT 1 FROM events WHERE type='work.obsolete'")


@pytest.mark.parametrize("change", [False, True])
def test_repeated_counters_do_not_extend_the_negotiation_forever(tmp_path, change):
    offers = []

    class Negotiate:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            proposal = p.get("proposal")
            if proposal and messages[-1]["role"] == "user" and len(offers) < 9:
                offers.append(proposal["version"])
                value = dict(proposal["terms"])
                if change:
                    value["deliverables"] = [f"alternative-{len(offers)}"]
                return tool("counter_proposal", "counter", {"request_id": key(), "proposal_id": proposal["id"],
                    "expected_version": proposal["version"], "terms": value})
            return {"role": "assistant", "content": "No agreement"}

    with TestClient(service(tmp_path, Negotiate(), Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        lid = lead["member_id"]
        pid = create(client, base, tokens[lid], goal, terms(others[0]["member_id"], lid))["proposal_id"]
        queue = scheduler(client)
        sweep(client, queue, rounds=5)
        current, = rows(client, queue, "SELECT current_version FROM delegation_proposals WHERE id=?", (pid,))
        assert offers
        if change:
            assert 1 < current["current_version"] <= 4
        else:
            assert current["current_version"] == 1
        assert not rows(client, queue, "SELECT * FROM delegation_tasks")
    with TestClient(service(tmp_path, Negotiate(), Sandbox())) as client:
        queue = scheduler(client)
        age_exhaustion(client, queue)
        sweep(client, queue)
        assert rows(client, queue, "SELECT outcome FROM goal_terminal_facts") == [{"outcome": "failed"}]
