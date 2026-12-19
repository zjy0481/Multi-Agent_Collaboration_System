"""Offline chat takeover and private reply receipts at the persistence boundary."""
import json

from fastapi.testclient import TestClient

from test_clarifications import ask
from test_collaboration import OPERATOR, app, auth, send, setup_team, snapshot
from test_delegation import key, ok
from test_harness_recovery import build
from test_promote_message import promote


def delivery(chat, event, session, purpose="message"):
    return dict(chat.db.execute("""
        SELECT * FROM message_deliveries WHERE event_id=? AND session_id=? AND purpose=?
    """, (event, session, purpose)).fetchone())


def claim(client, receipt, member, purpose="message"):
    runtime = client.app.state.runtime
    chat = client.app.state.collaboration
    session = member["session_id"]
    d = delivery(chat, receipt["event_id"], session, purpose)
    with runtime.db:
        payload = chat.execution_input(d, chat.auth.member(session))
        turn = runtime.create_turn(session, json.dumps(payload))
        runtime.db.execute("INSERT INTO scheduled_turns VALUES (?, ?, ?, ?)",
                           (turn, d["event_id"], session, purpose))
        runtime.db.execute("""
            UPDATE message_deliveries SET status='running'
            WHERE event_id=? AND session_id=? AND purpose=?
        """, (d["event_id"], session, purpose))
    return turn, payload


def finish(client, turn, reply, status="completed"):
    runtime = client.app.state.runtime
    chat = client.app.state.collaboration
    with runtime.db:
        runtime.db.execute("UPDATE turns SET status=?, reply=? WHERE id=?", (status, reply, turn))
        return chat.deliver_private_chat_reply(turn, reply)


def test_running_chat_continuation_takes_over_only_lead_old_path(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens = setup_team(client)
        other = others[0]
        source = send(client, base, OPERATOR, request_id=key(), text="Build a room booking system.",
                      mentions=[lead["member_id"], other["member_id"]])
        question = ask(client, lead, key(), source["message_id"], "How many rooms?")["question"]
        answer = send(client, base, OPERATOR, request_id=key(), reply_to=question["question_id"], text="Three")
        correction = send(client, base, OPERATOR, request_id=key(), reply_to=answer["message_id"], text="Four")
        old_turn, _ = client.portal.call(claim, client, answer, lead, "clarification.resume")
        assignment = ok(promote(client, base, source))
        assert ok(promote(client, base, source)) == assignment
        late = send(client, base, OPERATOR, request_id=key(), reply_to=correction["message_id"], text="Five")

        def inspect():
            chat = client.app.state.collaboration
            assert chat.promoted_chat_assignment_for_turn(old_turn) == assignment["message_id"]
            assert chat.promoted_chat_assignment(delivery(chat, correction["event_id"], lead["session_id"],
                                                          "clarification.correction")) == assignment["message_id"]
            assert chat.promoted_chat_assignment(delivery(chat, late["event_id"], lead["session_id"],
                                                          "clarification.correction")) is None
            other_work = delivery(chat, source["event_id"], other["session_id"])
            assert other_work["status"] == "pending" and chat.promoted_chat_assignment(other_work) is None
            formal = delivery(chat, assignment["event_id"], lead["session_id"])
            assert formal["status"] == "pending" and chat.promoted_chat_assignment(formal) is None
            assert delivery(chat, correction["event_id"], lead["session_id"],
                            "clarification.correction")["status"] == "completed"
            # Running work must remain running until the runtime's next safe point.
            assert delivery(chat, answer["event_id"], lead["session_id"], "clarification.resume")["status"] == "running"
            payload = chat.execution_input(formal, chat.auth.member(lead["session_id"]))
            assert [m["text"] for m in payload["prior_clarifications"]] == [
                "How many rooms?", "Three", "Four", "Five",
            ]

        client.portal.call(inspect)
        assert len([m for m in snapshot(client, base, OPERATOR)["messages"] if m["kind"] == "assignment"]) == 1


def private_replies(client, base, member, source):
    return [m for m in snapshot(client, base, OPERATOR)["messages"]
            if m["sender_id"] == member["member_id"] and m["recipient_id"] == "local-operator"
            and m["reply_to"] == source["message_id"]]


def test_private_final_reply_is_visible_once_even_after_restart(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, _, others, tokens = setup_team(client)
        member, outsider = others[:2]
        source = send(client, base, OPERATOR, request_id=key(), text="Progress?", recipient_id=member["member_id"])
        turn, payload = client.portal.call(claim, client, source, member)
        client.portal.call(finish, client, turn, "The local check passed.")
        client.portal.call(finish, client, turn, "The local check passed.")
        replies = private_replies(client, base, member, source)
        assert [m["text"] for m in replies] == ["The local check passed."]
        assert replies[0]["id"] not in {m["id"] for m in snapshot(client, base, tokens[outsider["member_id"]])["messages"]}
        assert replies[0]["id"] in {m["id"] for m in snapshot(client, base, tokens[member["member_id"]])["messages"]}
    with TestClient(app(tmp_path)) as client:
        client.portal.call(finish, client, turn, "The local check passed.")
        assert private_replies(client, base, member, source) == replies


def test_private_explicit_send_counts_without_tool_receipt_but_other_peer_does_not(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, _, others, tokens = setup_team(client)
        member, other = others[:2]
        source = send(client, base, OPERATOR, request_id=key(), text="Progress?", recipient_id=member["member_id"])
        turn, _ = client.portal.call(claim, client, source, member)
        chat = client.app.state.collaboration

        def explicit():
            return chat.execute_tool(member["session_id"], "send_message", json.dumps({
                "request_id": key(), "text": "Already replied.", "recipient_id": "local-operator",
            }), work_message_id=source["message_id"], work_turn_id=turn)

        assert client.portal.call(explicit)["ok"]
        client.portal.call(finish, client, turn, "Already replied again.")
        visible = [m for m in snapshot(client, base, OPERATOR)["messages"] if m["sender_id"] == member["member_id"]]
        assert [m["text"] for m in visible] == ["Already replied."]

        # A different conversation's tool message cannot suppress the user's reply.
        next_source = send(client, base, OPERATOR, request_id=key(), text="Second?", recipient_id=other["member_id"])
        next_turn, _ = client.portal.call(claim, client, next_source, other)
        result = client.portal.call(lambda: chat.execute_tool(other["session_id"], "send_message", json.dumps({
            "request_id": key(), "text": "Internal update", "recipient_id": member["member_id"],
        }), work_message_id=next_source["message_id"], work_turn_id=next_turn))
        assert result["ok"]
        client.portal.call(finish, client, next_turn, "Second answer.")
        assert [m["text"] for m in private_replies(client, base, other, next_source)] == ["Second answer."]


def test_private_reply_protects_other_thread_and_only_user_chat_is_projected(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens = setup_team(client)
        member, outsider = others[:2]
        secret = "PRIVATE: unreleased billing architecture"
        send(client, base, tokens[outsider["member_id"]], request_id=key(), text=secret, recipient_id=member["member_id"])
        source = send(client, base, OPERATOR, request_id=key(), text="Status?", recipient_id=member["member_id"])
        turn, payload = client.portal.call(claim, client, source, member)
        assert payload.get("private_chat") is True and secret not in json.dumps(payload)
        client.portal.call(finish, client, turn, f"Status. {secret} Bearer secret-value")
        replies = private_replies(client, base, member, source)
        assert len(replies) == 1
        assert secret not in replies[0]["text"] and "secret-value" not in replies[0]["text"]

        group = send(client, base, OPERATOR, request_id=key(), text="General group chat")
        group_turn, _ = client.portal.call(claim, client, group, lead)
        client.portal.call(finish, client, group_turn, "Internal group draft")
        formal = send(client, base, OPERATOR, request_id=key(), text="Formal private task",
                      recipient_id=lead["member_id"], kind="assignment")
        formal_turn, _ = client.portal.call(claim, client, formal, lead)
        client.portal.call(finish, client, formal_turn, "Internal formal draft")
        texts = [m["text"] for m in snapshot(client, base, OPERATOR)["messages"]]
        assert "Internal group draft" not in texts and "Internal formal draft" not in texts


def test_replan_user_clarification_restores_task_and_original_delivery(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, owner, _, tokens, goal, task, _ = build(client)
        chat = client.app.state.collaboration
        delegation = chat.delegation

        def notify():
            lead_actor = chat.auth.member(lead["session_id"])
            owner_actor = chat.auth.member(owner["session_id"])
            live = delegation._task(lead_actor.team_id, task)
            with chat.db:
                event = delegation.results._event(live, delegation.results.status(live), "task.replan")
                message = delegation._notify(lead_actor.team_id, owner_actor, event, recipient=lead_actor.id,
                    targets=[lead_actor.session_id], text="Replan the stalled work", mentions=[], purpose="task.replan")
            row = chat.db.execute("SELECT seq FROM team_messages WHERE id=?", (message,)).fetchone()
            return {"message_id": message, "event_id": row[0]}, live["source_message_id"]

        notice, source = client.portal.call(notify)
        turn, _ = client.portal.call(claim, client, notice, lead, "task.replan")
        result = client.portal.call(lambda: chat.execute_tool(lead["session_id"], "ask_human", json.dumps({
            "request_id": key(), "text": "May we narrow scope?", "source_message_id": source,
        }), work_message_id=notice["message_id"], work_turn_id=turn))
        assert result["ok"], result
        question = result["result"]["question"]["question_id"]
        answer = send(client, base, OPERATOR, request_id=key(), reply_to=question, text="Yes")
        payload = client.portal.call(lambda: chat.execution_input(
            delivery(chat, answer["event_id"], lead["session_id"], "clarification.resume"),
            chat.auth.member(lead["session_id"])))
        assert payload["work_purpose"] == "task.replan"
        assert payload["work_message_id"] == notice["message_id"]
        assert payload["task"]["id"] == task


def test_private_reply_redacts_credentials_and_role_prompt_and_cannot_read_other_private_thread(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, _, others, tokens = setup_team(client)
        member, outsider = others[:2]
        hidden = send(client, base, tokens[outsider["member_id"]], request_id=key(),
                      text="Internal engineering details", recipient_id=member["member_id"])
        first = send(client, base, OPERATOR, request_id=key(), text="Previous question?", recipient_id=member["member_id"])
        source = send(client, base, OPERATOR, request_id=key(), text="Status?", recipient_id=member["member_id"])
        turn, payload = client.portal.call(claim, client, source, member)
        assert [m["id"] for m in payload["prior_private_messages"]] == [first["message_id"]]
        chat = client.app.state.collaboration
        denied = client.portal.call(lambda: chat.execute_tool(member["session_id"], "get_message", json.dumps({
            "message_id": hidden["message_id"],
        }), work_turn_id=turn))
        allowed = client.portal.call(lambda: chat.execute_tool(member["session_id"], "get_message", json.dumps({
            "message_id": first["message_id"],
        }), work_turn_id=turn))
        assert denied["status"] == 404 and allowed["result"]["id"] == first["message_id"]
        client.portal.call(finish, client, turn, f"Check passed. Bearer fake-secret {OPERATOR}")
        receipt, = private_replies(client, base, member, source)
        assert "Check passed." in receipt["text"]
        assert "fake-secret" not in receipt["text"] and OPERATOR not in receipt["text"]

        next_source = send(client, base, OPERATOR, request_id=key(), text="Next?", recipient_id=member["member_id"])
        next_turn, _ = client.portal.call(claim, client, next_source, member)
        prompt = client.portal.call(lambda: chat.teams.session(member["session_id"])["prompt"])
        client.portal.call(finish, client, next_turn, prompt)
        receipt, = private_replies(client, base, member, next_source)
        assert prompt not in receipt["text"]


def test_private_question_cannot_post_a_role_prompt_or_block_on_rejected_text(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, member, _, _ = setup_team(client)
        chat = client.app.state.collaboration
        source = send(client, base, OPERATOR, request_id=key(), text="下一步？", recipient_id=member["member_id"])
        turn, _ = client.portal.call(claim, client, source, member)
        prompt = client.portal.call(lambda: chat.teams.session(member["session_id"])["prompt"])

        def post(text):
            return chat.execute_tool(member["session_id"], "ask_human", json.dumps({
                "request_id": key(), "source_message_id": source["message_id"], "text": text,
            }), work_turn_id=turn, work_message_id=source["message_id"])

        rejected = client.portal.call(post, prompt)
        assert not rejected["ok"] and prompt not in str(rejected)
        assert not snapshot(client, base, OPERATOR)["questions"]
        assert client.portal.call(post, "是否需要导出？")["ok"]
        message, = private_replies(client, base, member, source)
        assert message["kind"] == "question" and message["text"] == "是否需要导出？"


def test_distinct_explicit_private_sends_and_final_text_produce_one_thread_reply(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, member, _, _ = setup_team(client)
        source = send(client, base, OPERATOR, request_id=key(), text="进展？", recipient_id=member["member_id"])
        turn, _ = client.portal.call(claim, client, source, member)
        chat = client.app.state.collaboration

        def reply(request, text):
            return chat.execute_tool(member["session_id"], "send_message", json.dumps({
                "request_id": request, "recipient_id": "local-operator", "text": text,
            }), work_turn_id=turn, work_message_id=source["message_id"])

        request = key()
        original = client.portal.call(reply, request, "答复一次")
        assert original["ok"] and client.portal.call(reply, request, "答复一次") == original
        assert not client.portal.call(reply, key(), "重复答复")["ok"]
        client.portal.call(finish, client, turn, "最终文本")
    with TestClient(app(tmp_path)) as client:
        client.portal.call(finish, client, turn, "最终文本")
        result, = [m for m in snapshot(client, base, OPERATOR)["messages"] if m["sender_id"] == member["member_id"]]
        assert result["text"] == "答复一次" and result["reply_to"] == source["message_id"]


def test_ordinary_private_status_exposes_only_sanitized_visible_execution(tmp_path):
    from test_delivery_priority import scheduler
    from test_harness_recovery import service
    from test_scheduler import Sandbox
    from test_work_handoffs import TimedOut, sweep

    model = TimedOut(response="text")
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal, model.task, model.version = build(client)
        sweep(client, scheduler(client), rounds=5)
        assert len(model.handoffs) == 3
        source = send(client, base, OPERATOR, request_id=key(), text="怎么还没好？", recipient_id=lead["member_id"])
        _, payload = client.portal.call(claim, client, source, lead)
        task, = payload["visible_work"]
        assert task["status"] == "ready" and task["execution"]["status"] == "blocked"
        assert "失败" in task["execution"]["detail"]
        assert "SECRET" not in str(task) and "one check" not in str(task)


def test_private_recoverable_turn_does_not_publish_technical_errors_and_terminal_failure_has_receipt(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, _, others, _ = setup_team(client)
        member = others[0]
        source = send(client, base, OPERATOR, request_id=key(), text="A question", recipient_id=member["member_id"])
        turn, _ = client.portal.call(claim, client, source, member)
        client.portal.call(finish, client, turn, "internal error", "recoverable")
        assert not private_replies(client, base, member, source)
        runtime = client.app.state.runtime

        def recovery_state(state):
            with runtime.db:
                runtime.db.execute("""
                    INSERT INTO work_recovery(turn_id,source_id,session_id,generation,attempts,state,reason,updated_at)
                    VALUES (?, ?, ?, 1, 1, ?, 'transient', 1)
                    ON CONFLICT(turn_id) DO UPDATE SET state=excluded.state
                """, (turn, source["message_id"], member["session_id"], state))

        client.portal.call(recovery_state, "retrying")
        client.portal.call(finish, client, turn, "internal error", "failed")
        assert not private_replies(client, base, member, source)
        client.portal.call(recovery_state, "blocked")
        client.portal.call(finish, client, turn, "internal error", "failed")
        receipt, = private_replies(client, base, member, source)
        assert "internal error" not in receipt["text"]


def test_legacy_explicit_send_with_unfinished_tool_receipt_is_not_duplicated(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, _, others, tokens = setup_team(client)
        member = others[0]
        source = send(client, base, OPERATOR, request_id=key(), text="Question", recipient_id=member["member_id"])
        turn, _ = client.portal.call(claim, client, source, member)
        request = {"request_id": key(), "text": "Existing visible reply", "recipient_id": "local-operator"}
        # Simulate a tool send on the older implementation before its journal
        # moved from started to completed, with no private reply association.
        send(client, base, tokens[member["member_id"]], **request)
        runtime = client.app.state.runtime

        def started():
            with runtime.db:
                assert runtime.journal.start_tool(turn, 1, 1, 0, "legacy", "send_message", json.dumps(request))

        client.portal.call(started)
        client.portal.call(finish, client, turn, "Duplicate reply")
        visible = [m["text"] for m in snapshot(client, base, OPERATOR)["messages"]
                   if m["sender_id"] == member["member_id"]]
        assert visible == ["Existing visible reply"]


def test_activity_projects_nonempty_environment_requests_only_for_its_team(tmp_path, monkeypatch):
    with TestClient(app(tmp_path)) as client:
        base, _, _, _ = setup_team(client)
        team = base.rsplit("/", 1)[-1]
        runtime = client.app.state.runtime
        records = [{"id": "request-id", "status": "pending", "reason": "offline fixture"}]

        class Environment:
            def requests(self, team_id):
                return records if team_id == team else []

        monkeypatch.setattr(runtime, "environment", Environment(), raising=False)
        result = ok(client.get(f"{base}/activity", headers=auth(OPERATOR)))
        assert result["environment_requests"] == records
        records.clear()
        result = ok(client.get(f"{base}/activity", headers=auth(OPERATOR)))
        assert "environment_requests" not in result


def test_private_reply_with_short_other_thread_secret_uses_safe_receipt(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, _, others, tokens = setup_team(client)
        member, outsider = others[:2]
        send(client, base, tokens[outsider["member_id"]], request_id=key(),
             text="SECRET", recipient_id=member["member_id"])
        source = send(client, base, OPERATOR, request_id=key(), text="Status?", recipient_id=member["member_id"])
        turn, _ = client.portal.call(claim, client, source, member)
        client.portal.call(finish, client, turn, "Check passed, private code: SECRET.")
        receipt, = private_replies(client, base, member, source)
        assert "SECRET" not in receipt["text"]
