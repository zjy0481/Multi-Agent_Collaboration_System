"""Exercise decision scoping and safe chat handover in the real Runtime."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import ModelUnavailable, model_request_context
from test_clarifications import ask
from test_collaboration import OPERATOR, auth, send, setup_team, snapshot
from test_delegation import key, ok
from test_delivery_priority import scheduler
from test_harness_recovery import build, run_until_idle, service
from test_promote_message import promote
from test_scheduler import Sandbox, current_delivery, tool
from test_work_handoffs import rows, sweep


@pytest.mark.parametrize("answered", [False, True])
def test_unpromoted_group_chat_cannot_issue_an_unlisted_tool_even_after_answers(tmp_path, answered):
    class Chat:
        def __init__(self):
            self.names = []

        async def complete(self, messages, tools):
            context = current_delivery(messages)
            if context["delivery"]["purpose"] == ("clarification.resume" if answered else "message"):
                self.names.append({t["function"]["name"] for t in tools})
                if len(self.names) <= 5:
                    return tool("run_command", f"forged-{len(self.names)}", {"command": "must not run"})
            return {"role": "assistant", "content": "Done"}

    chat, sandbox = Chat(), Sandbox()
    with TestClient(service(tmp_path, chat, sandbox)) as client:
        base, lead, _, _ = setup_team(client)
        source = send(client, base, OPERATOR, request_id=key(), text="看看怎么做")
        if answered:
            question = ask(client, lead, key(), source["message_id"], "Which rooms?")["question"]
            send(client, base, OPERATOR, request_id=key(), reply_to=question["question_id"], text="A and B")
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert not sandbox.commands
        assert 0 < len(chat.names) <= 4
        assert all("ask_human" in names and not {"run_command", "run_validation", "create_file"} & names
                   for names in chat.names)
        assert not rows(client, queue, "SELECT * FROM team_goals")
        assert not rows(client, queue, "SELECT * FROM environment_waits")
        failed, = rows(client, queue, "SELECT id FROM turns WHERE role=? AND status='failed'", (lead["session_id"],))
        url = f"/v1/sessions/{lead['session_id']}/turns/{failed['id']}/retry"
        assert client.post(url, headers=auth(OPERATOR)).status_code == 409


def test_promoting_while_answer_is_in_flight_stops_obsolete_tools(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    sandbox = Sandbox()
    assignments = []

    class Chat:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "clarification.resume" and not entered.is_set():
                entered.set()
                await release.wait()
                return tool("run_command", "obsolete", {"command": "must not run"})
            if p["message"]["kind"] == "assignment":
                assignments.append(p)
            return {"role": "assistant", "content": "Done"}

    with TestClient(service(tmp_path, Chat(), sandbox)) as client:
        base, lead, others, tokens = setup_team(client)
        source = send(client, base, OPERATOR, request_id=key(), text="Build the conference service")
        question = ask(client, lead, key(), source["message_id"], "Which rooms?")["question"]
        send(client, base, OPERATOR, request_id=key(), reply_to=question["question_id"], text="A and B")
        queue = scheduler(client)

        async def start():
            job = queue._claim_one()
            queue.runtime.launch(*job)
            await asyncio.wait_for(entered.wait(), 3)
        client.portal.call(start)
        formal = ok(promote(client, base, source))

        async def finish():
            release.set()
            await queue.runtime.active[lead["session_id"]].task
        client.portal.call(finish)
        run_until_idle(client, queue)
        assert not sandbox.commands
        assert len(assignments) == 1
        assert assignments[0]["message"]["id"] == formal["message_id"]
        assert assignments[0]["prior_clarifications"][-1]["text"] == "A and B"


def test_operator_private_reply_is_once_only_and_isolated_from_role_history(tmp_path):
    class Personal:
        def __init__(self):
            self.history = []
            self.tools = set()

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p.get("private_chat"):
                self.history = messages
                self.tools = {t["function"]["name"] for t in tools}
                return {"role": "assistant", "content": "正在检查获批的版本。"}
            return {"role": "assistant", "content": "private-peer-draft"}

    model = Personal()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        queue = scheduler(client)
        send(client, base, tokens[others[0]["member_id"]], request_id=key(),
             recipient_id=lead["member_id"], text="other-peer-only")
        run_until_idle(client, queue)
        source = send(client, base, OPERATOR, request_id=key(), text="进度如何？", recipient_id=lead["member_id"])
        run_until_idle(client, queue)
        replies = [m for m in snapshot(client, base, OPERATOR)["messages"]
                   if m["reply_to"] == source["message_id"] and m["sender_id"] == lead["member_id"]]
        assert [m["text"] for m in replies] == ["正在检查获批的版本。"]
        assert replies[0]["recipient_id"] == "local-operator"
        assert not {"run_command", "publish_artifact", "create_file"} & model.tools
        assert "other-peer-only" not in json.dumps(model.history)
        assert "private-peer-draft" not in json.dumps(model.history)


def test_private_conversation_cannot_invoke_unlisted_workspace_tools_or_relay_to_group(tmp_path):
    class Personal:
        calls = 0

        async def complete(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return tool("run_command", "bad", {"command": "read secret"})
            assert json.loads(messages[-1]["content"])["ok"] is False
            if self.calls == 2:
                return tool("send_message", "public", {"text": "leaked text"})
            return {"role": "assistant", "content": "我会在本会话回答。"}

    sandbox = Sandbox()
    with TestClient(service(tmp_path, Personal(), sandbox)) as client:
        base, lead, others, tokens = setup_team(client)
        send(client, base, OPERATOR, request_id=key(), text="进度如何？", recipient_id=lead["member_id"])
        run_until_idle(client, scheduler(client))
        assert not sandbox.commands
        assert [m["text"] for m in snapshot(client, base, OPERATOR)["messages"]] == ["进度如何？", "我会在本会话回答。"]


def test_refocusing_on_huge_decision_retains_evidence_and_reduces_actual_input(tmp_path):
    class LargeDecision:
        def __init__(self):
            self.inputs = []
            self.replan_profile = None

        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "task.replan":
                self.replan_profile = model_request_context.get().get("profile")
            if p["delivery"]["purpose"] == "task.assigned":
                self.inputs.append((messages, tools))
                if len(self.inputs) == 1:
                    return {**tool("run_command", "smoke-check", {"command": "smoke"}),
                            "reasoning_content": "x" * 49_000}
                raise ModelUnavailable("model request timed out")
            return {"role": "assistant", "content": "Noted"}

    model, sandbox = LargeDecision(), Sandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        *_, task, version = build(client)
        queue = scheduler(client)
        sweep(client, queue)
        assert len(model.inputs) == 4 and len(sandbox.commands) == 1
        before, after = model.inputs[1], model.inputs[3]
        assert len(json.dumps(after)) < len(json.dumps(before)) * 0.8
        assert current_delivery(after[0])["task"]["id"] == task
        assert "smoke-check" in json.dumps(after[0])
        assert model.replan_profile == "work"
        assert {"submit_result", "get_current_work"} <= {t["function"]["name"] for t in after[1]}
        assert "review_result" not in {t["function"]["name"] for t in after[1]}
        compaction, = rows(client, queue, "SELECT payload FROM events WHERE type='model.context_compacted'")
        entry = json.loads(compaction["payload"])
        assert entry["reduced"] and not entry["fallback"] and entry["tool_chars"] > 0
        assert entry["before_chars"] > entry["after_chars"]
        assert "x" * 80 not in str(entry)
