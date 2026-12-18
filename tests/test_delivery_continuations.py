"""Security and liveness at boundaries between two scheduled deliveries."""
import json

import pytest
from fastapi.testclient import TestClient

from test_chat_handoff import claim, finish, private_replies
from test_clarifications import ask
from test_collaboration import OPERATOR, app, auth, send, setup_team, snapshot
from test_delegation import context, key, ok, terms
from test_delivery_priority import scheduler
from test_git_approvals import FileSandbox, GitModel, approvals, create_app_for_test, decision_payload, prepare_target
from test_harness_recovery import run_until_idle, service
from test_scheduler import Sandbox, current_delivery, tool, turns, wait_until
from test_task_results import publish, register, submission
from test_work_handoffs import rows


def test_reply_for_one_question_is_not_an_acknowledgement_of_the_next(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, _, _ = setup_team(client)
        first, second = [send(client, base, OPERATOR, request_id=key(), text=text,
                              recipient_id=lead["member_id"]) for text in ("第一问", "第二问")]
        chat = client.app.state.collaboration
        same_arguments = json.dumps({"request_id": key(), "text": "第一答", "recipient_id": "local-operator"})

        def reply(source, turn):
            return chat.execute_tool(lead["session_id"], "send_message", same_arguments,
                                     work_turn_id=turn, work_message_id=source["message_id"])

        a, _ = client.portal.call(claim, client, first, lead)
        receipt = client.portal.call(reply, first, a)
        assert receipt["ok"] and client.portal.call(reply, first, a) == receipt
        client.portal.call(finish, client, a, "Duplicate")
        b, _ = client.portal.call(claim, client, second, lead)
        client.portal.call(reply, second, b)
        client.portal.call(finish, client, b, "第二答")
        assert [m["text"] for m in private_replies(client, base, lead, first)] == ["第一答"]
        assert [m["text"] for m in private_replies(client, base, lead, second)] == ["第二答"]


def test_failed_reuse_of_unthreaded_legacy_receipt_cannot_silence_a_new_question(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, _, tokens = setup_team(client)
        member = lead["member_id"]
        _, second = [send(client, base, OPERATOR, request_id=key(), recipient_id=member, text=text)
                     for text in ("第一问", "第二问")]
        arguments = {"request_id": key(), "text": "旧版第一答", "recipient_id": "local-operator"}
        send(client, base, tokens[member], **arguments)
        turn, _ = client.portal.call(claim, client, second, lead)

        def reuse_failed():
            runtime = client.app.state.runtime
            raw = json.dumps(arguments)
            with runtime.db:
                assert runtime.journal.start_tool(turn, 1, 1, 0, "retry", "send_message", raw)
            result = client.app.state.collaboration.execute_tool(
                lead["session_id"], "send_message", raw, work_turn_id=turn, work_message_id=second["message_id"])
            assert not result["ok"] and result["status"] == 409
            with runtime.db:
                assert runtime.journal.complete_tool(turn, 1, 1, 0, result)

        client.portal.call(reuse_failed)
        client.portal.call(finish, client, turn, "第二答")
        assert [m["text"] for m in private_replies(client, base, lead, second)] == ["第二答"]


@pytest.mark.parametrize("sent", ["exact", "conflict", "other_turn"])
def test_upgrade_started_private_send_reconciles_only_the_exact_effect(tmp_path, sent):
    class Chat:
        async def complete(self, messages, tools):
            return {"role": "assistant", "content": "恢复后的答复"}

    with TestClient(service(tmp_path, Chat(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        queue = scheduler(client)
        if sent == "other_turn":
            first = send(client, base, OPERATOR, request_id=key(), recipient_id=lead["member_id"], text="第一问")
        source = send(client, base, OPERATOR, request_id=key(), recipient_id=lead["member_id"], text="我的问题")
        request = {"request_id": key(), "recipient_id": "local-operator", "text": "旧答复"}
        if sent == "other_turn":
            # Both questions predate the unthreaded post. Only the first turn
            # has a completed tool receipt, despite identical arguments.
            original, _ = client.portal.call(claim, client, first, lead)
            previous = send(client, base, tokens[lead["member_id"]], **request)

            def old_completed():
                journal = queue.runtime.journal
                with queue.db:
                    assert journal.start_tool(original, 1, 1, 0, "old", "send_message", json.dumps(request))
                    assert journal.complete_tool(original, 1, 1, 0, {"ok": True, "result": previous})
                    queue.db.execute("UPDATE turns SET status='completed' WHERE id=?", (original,))
                    queue.db.execute("UPDATE message_deliveries SET status='completed' WHERE message_id=?",
                                     (first["message_id"],))

            client.portal.call(old_completed)
        _, turn, *_ = client.portal.call(queue._claim_one)

        def legacy_started():
            journal = queue.runtime.journal
            cp = journal.checkpoint(turn)
            history = cp["history"]
            payload = json.loads(history[0]["content"])
            for field in ("private_chat", "prior_private_messages", "visible_work", "platform_guidance"):
                payload.pop(field, None)
            history[0]["content"] = json.dumps(payload)
            history.append(tool("send_message", "legacy", request))
            with queue.db:
                assert journal.advance(turn, cp["generation"], 1, "tools", history)
                assert journal.start_tool(turn, cp["generation"], 1, 0, "legacy", "send_message", json.dumps(request))

        client.portal.call(legacy_started)
        # Simulate the business transaction alone. A request-id conflict is not a send.
        actual = {**request, "text": "不相关的旧答复"} if sent == "conflict" else request
        if sent != "other_turn":
            previous = send(client, base, tokens[lead["member_id"]], **actual)
    with TestClient(service(tmp_path, Chat(), Sandbox())) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        messages = [m["text"] for m in snapshot(client, base, OPERATOR)["messages"]
                    if m["sender_id"] == lead["member_id"]]
        receipt = client.portal.call(queue.runtime.journal.receipt, turn, 1, 0)
        if sent == "exact":
            assert messages == ["旧答复"]
            assert receipt["result"]["ok"] and receipt["result"]["result"]["message_id"] == previous["message_id"]
        else:
            assert messages == [actual["text"], "恢复后的答复"]
            assert not receipt["result"]["ok"]
            assert len(private_replies(client, base, lead, source)) == 1


@pytest.mark.parametrize("phase", ["model", "tools"])
def test_upgrade_private_checkpoint_rebuilds_thread_before_history_and_dispatch(tmp_path, phase):
    seen = []

    class Chat:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["message"]["text"] == "Other conversation":
                return {"role": "assistant", "content": "Other thread notes"}
            seen.append((p, messages, {t["function"]["name"] for t in tools}))
            if messages[-1]["role"] == "user":
                return tool("send_message", "relay", {"text": "Unexpected public message"})
            return {"role": "assistant", "content": "已在私聊处理"}

    with TestClient(service(tmp_path, Chat(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        queue = scheduler(client)
        other = send(client, base, tokens[others[0]["member_id"]], request_id=key(),
                     recipient_id=lead["member_id"], text="Other conversation")
        run_until_idle(client, queue)
        source = send(client, base, OPERATOR, request_id=key(), text="旧版私聊", recipient_id=lead["member_id"])
        job = client.portal.call(queue._claim_one)
        journal = queue.runtime.journal

        def legacy_checkpoint():
            checkpoint = journal.checkpoint(job[1])
            history = checkpoint["history"]
            payload = json.loads(history[0]["content"])
            for field in ("private_chat", "prior_private_messages", "visible_work", "platform_guidance"):
                payload.pop(field, None)
            history[0]["content"] = json.dumps(payload)
            # A pre-upgrade turn could read a peer DM and a private workspace
            # file. Keep those receipts for audit, never for the next answer.
            calls = [tool("get_message", "peer", {"message_id": other["message_id"]}),
                     tool("read_file", "file", {"path": "private.md"})]
            batch = calls[0]
            batch["tool_calls"].extend(calls[1]["tool_calls"])
            batch["reasoning_content"] = "old-private-reasoning"
            history.append(batch)
            if phase == "tools":
                batch["tool_calls"].extend(tool("send_message", "pending", {
                    "text": "pending-secret", "recipient_id": "local-operator"})["tool_calls"])
            with queue.db:
                for position, text in enumerate(["Other conversation", "private-file-secret"]):
                    call = batch["tool_calls"][position]
                    fn = call["function"]
                    result = {"ok": True, "result": {"text": text}}
                    assert journal.start_tool(job[1], checkpoint["generation"], 1, position, call["id"],
                                              fn["name"], fn["arguments"])
                    assert journal.complete_tool(job[1], checkpoint["generation"], 1, position, result)
                    if phase == "model":
                        history.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)})
                assert journal.advance(job[1], checkpoint["generation"], 1, phase, history)

        client.portal.call(legacy_checkpoint)
    with TestClient(service(tmp_path, Chat(), Sandbox())) as client:
        run_until_idle(client, scheduler(client))
        assert seen and all(p.get("private_chat") and "create_file" not in tools for p, _, tools in seen)
        for secret in ("Other thread notes", "Other conversation", "old-private-reasoning",
                       "private-file-secret", "pending-secret"):
            assert all(secret not in json.dumps(messages) for _, messages, _ in seen)
        journal = client.app.state.runtime.journal
        assert client.portal.call(journal.receipt, job[1], 1, 1)["result"]["result"]["text"] == "private-file-secret"
        assert [m["text"] for m in private_replies(client, base, lead, source)] == ["已在私聊处理"]
        assert "Unexpected public message" not in str(snapshot(client, base, OPERATOR)["messages"])


def test_progress_correction_does_not_gain_legacy_private_submission_permission(tmp_path):
    visits = []

    class Chat:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "clarification.correction" and not visits:
                visits.append(p)
                return tool("submit_result", "hidden", {"task_id": task, **submission(version)})
            return {"role": "assistant", "content": "OK"}

    with TestClient(service(tmp_path, Chat(), Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        task = register(client, base, lead["member_id"], tokens, goal, terms(lead["member_id"], others[0]["member_id"]))
        version = publish(client, base, lead, [others[0]], b"draft")
        original = snapshot(client, base, OPERATOR)["goals"][0]["source_message_id"]
        progress = send(client, base, OPERATOR, request_id=key(), recipient_id=lead["member_id"],
                        kind="nudge", text="进度？", reply_to=original)
        question = ask(client, lead, key(), progress["message_id"], "看哪项？")["question"]
        answer = send(client, base, OPERATOR, request_id=key(), text="第一项", reply_to=question["question_id"])
        queue = scheduler(client)
        run_until_idle(client, queue)
        send(client, base, OPERATOR, request_id=key(), text="第二项", reply_to=answer["message_id"])
        run_until_idle(client, queue)
        assert visits and visits[0]["private_chat"]
        assert not rows(client, queue, "SELECT * FROM task_submissions")
        assert visits[0]["source_message"]["id"] == progress["message_id"]


def test_upgrade_private_git_result_cannot_send_a_group_message(tmp_path, monkeypatch):
    class Chat(GitModel):
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "git.result":
                self.notifications.append(p)
                if len(self.notifications) == 1:
                    return tool("send_message", "public", {"text": "Unexpected group post"})
                return {"role": "assistant", "content": "操作已拒绝"}
            return await super().complete(messages, tools)

    prepare_target(tmp_path)
    model = Chat()
    with monkeypatch.context() as legacy:
        # Only the old version could initiate Git work in this private turn.
        legacy.setattr("collaboration_runtime.runtime.scope_tools", lambda tools, **kw: tools)
        legacy.setattr("collaboration_runtime.runtime.tool_restriction", lambda *a, **kw: None)
        with TestClient(create_app_for_test(tmp_path, model, FileSandbox())) as client:
            base, lead, _, tokens = setup_team(client)
            send(client, base, OPERATOR, request_id=key(), recipient_id=lead["member_id"], text="旧版请求")
            approval = wait_until(lambda: next(iter(approvals(client, base)), None))
            wait_until(lambda: any(t["status"] == "waiting_approval"
                                   for t in turns(client, lead["session_id"], tokens[lead["member_id"]])))
    with TestClient(create_app_for_test(tmp_path, model, FileSandbox())) as client:
        ok(client.post(f"/v1/approvals/{approval['approval_id']}/decision", headers=auth(OPERATOR),
                       json=decision_payload(approval, "reject", key())))
        wait_until(lambda: len(model.notifications) >= 2)
        assert all(p.get("private_chat") for p in model.notifications)
        result = {"message_id": model.notifications[0]["message"]["id"]}
        reply, = wait_until(lambda: private_replies(client, base, lead, result))
        assert reply["text"] == "操作已拒绝"
        assert "Unexpected group post" not in str(snapshot(client, base, OPERATOR)["messages"])


def test_git_result_in_chat_keeps_the_chat_tool_boundary_and_budget(tmp_path):
    class Chat(GitModel):
        async def complete(self, messages, tools):
            if current_delivery(messages)["delivery"]["purpose"] == "git.result":
                self.notifications.append({t["function"]["name"] for t in tools})
                if len(self.notifications) <= 5:
                    return tool("run_command", f"forged-{len(self.notifications)}", {"command": "forbidden"})
                return {"role": "assistant", "content": "Finished"}
            return await super().complete(messages, tools)

    prepare_target(tmp_path)
    model, sandbox = Chat(), FileSandbox()
    with TestClient(create_app_for_test(tmp_path, model, sandbox)) as client:
        base, lead, _, tokens = setup_team(client)
        send(client, base, OPERATOR, request_id=key(), text="Commit and request push")
        approval = wait_until(lambda: next(iter(approvals(client, base)), None))
        ok(client.post(f"/v1/approvals/{approval['approval_id']}/decision", headers=auth(OPERATOR),
                       json=decision_payload(approval, "reject", key())))
        failed = wait_until(lambda: next((t for t in turns(client, lead["session_id"], tokens[lead["member_id"]])
                                          if t["status"] == "failed" and model.notifications), None))
        assert not sandbox.commands
        assert len(model.notifications) == 4 and all("run_command" not in t for t in model.notifications)

        def pre_upgrade():
            runtime = client.app.state.runtime
            turn_id = failed["turn_id"]
            cp = runtime.journal.checkpoint(turn_id)
            first = cp["history"][0]
            payload = json.loads(first["content"])
            assert payload.pop("source_message")["kind"] == "chat"
            first["content"] = json.dumps(payload)
            with runtime.db:
                assert runtime.journal.advance(turn_id, cp["generation"], cp["step"], cp["phase"], cp["history"])

        client.portal.call(pre_upgrade)
        url = f"/v1/sessions/{lead['session_id']}/turns/{failed['turn_id']}/retry"
        assert client.post(url, headers=auth(OPERATOR)).status_code == 409
