"""Harness projections use recorded measurements, readable deliveries and frozen boundaries."""
from datetime import datetime, timedelta, timezone
import json

from fastapi.testclient import TestClient

from collaboration_runtime.model import model_request_context
from test_clarifications import ask
from test_collaboration import OPERATOR, auth, send, setup_team
from test_delegation import key, ok
from test_delivery_priority import scheduler
from test_evaluation_reports import report
from test_goal_lifecycle import assignment, goal, terminate
from test_harness_recovery import build, service, run_until_idle
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import decision, submission


class Acknowledge:
    async def complete(self, messages, tools):
        return {"role": "assistant", "content": "Noted"}


def test_model_input_context_and_attempt_stages_respect_acl_and_terminal(tmp_path):
    with TestClient(service(tmp_path, Acknowledge(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        source = assignment(client, base, "Original")
        goal_id = goal(client, base, tokens[lead["member_id"]], source)["goal_id"]
        private = send(client, base, OPERATOR, request_id=key(), kind="supplement",
                       reply_to=source["message_id"], recipient_id=others[0]["member_id"], text="Private")
        queue = scheduler(client)
        run_until_idle(client, queue)

        def add_measurements():
            db = queue.db
            with db:
                db.execute("DELETE FROM events WHERE type='model.input'")
                def turn(receipt):
                    return db.execute("SELECT turn_id FROM scheduled_turns WHERE event_id=?",
                                      (receipt["event_id"],)).fetchone()[0]
                clear, hidden = turn(source), turn(private)
                now = datetime.now(timezone.utc).isoformat()
                def event(turn_id, kind, **data):
                    queue.runtime._event(turn_id, kind, occurred_at=now, **data)
                event(clear, "model.input", step=1, generation=0, message_chars=150, tool_chars=30,
                      estimated_input_tokens=64, context_window_tokens=1_000_000, output_reserve_tokens=65536,
                      tool_tokens=12, input_limit_tokens=860000, calibrated=True,
                      tools=3, available_tools=8, max_calls=4, text="PRIVATE-PROMPT")
                event(clear, "model.input", step=2, message_chars=80, tool_chars=None, tools=1)
                event(clear, "model.context_compacted", before_chars=150, after_chars=80,
                      before_tokens=64, after_tokens=38, reason="provider_overflow", strategy="checkpoint",
                      summary="PRIVATE-PROMPT",
                      reduced=True, fallback=False, step=2)
                event(clear, "model.context_retained", before_chars=80, after_chars=90,
                      reduced=False, fallback=True, fallback_reason="half_budget_unavailable")
                event(clear, "model.context_compacted", chars=90)  # Historical branch entry, not evidence of reduction.
                event(clear, "model.attempt", outcome="success", duration_ms=120, request_wait_ms=100,
                      response_handling_ms=20, usage={"total_tokens": 11, "prompt_tokens": 8})
                event(clear, "model.attempt", outcome="timeout", duration_ms=200, request_wait_ms=200,
                      response_handling_ms=None, usage={"total_tokens": None})
                event(clear, "model.attempt", outcome="success", usage={})  # Legacy missing measurements.
                event(hidden, "model.input", message_chars=999, tool_chars=222, tools=9, estimated_input_tokens=999)
                event(hidden, "model.attempt", outcome="success", request_wait_ms=999,
                      usage={"total_tokens": 41})
                return clear, now

        turn, timestamp = client.portal.call(add_measurements)
        viewed = report(client, goal_id, tokens[lead["member_id"]])["latency"]
        assert [row["message_chars"] for row in viewed.get("model_inputs", [])] == [150, 80]
        assert viewed["model_inputs"][0]["tool_chars"] == 30
        assert viewed["model_inputs"][0]["available_tools"] == 8
        first = viewed["model_inputs"][0]
        assert first["estimated_input_tokens"] == 64 and first["tool_tokens"] == 12 and first["calibrated"] is True
        assert first["input_limit_tokens"] == 860000 and first["output_reserve_tokens"] == 65536
        assert first["context_window_tokens"] == 1_000_000
        assert "estimated_input_tokens" not in viewed["model_inputs"][1]
        adjustment = viewed["context_adjustments"][0]
        assert adjustment["before_tokens"] == 64 and adjustment["after_tokens"] == 38
        assert adjustment["reason"] == "provider_overflow" and adjustment["strategy"] == "checkpoint"
        assert "summary" not in adjustment
        assert viewed["model_inputs"][1].get("tool_chars") is None
        assert "PRIVATE-PROMPT" not in json.dumps(viewed)
        assert viewed["attempts"][0]["request_wait_ms"] == 100
        assert viewed["attempts"][0]["response_handling_ms"] == 20
        assert viewed["attempts"][1].get("response_handling_ms") is None
        assert viewed["attempts"][2].get("request_wait_ms") is None
        metrics = viewed["harness"]
        assert metrics["model_input_sizes"]["estimated_input_tokens"] == {"observations": 1, "total": 64, "max": 64}
        assert metrics["model_input_sizes"]["message_chars"] == {"observations": 2, "total": 230, "max": 150}
        assert metrics["model_input_sizes"]["tool_chars"] == {"observations": 1, "total": 30, "max": 30}
        assert metrics["request_wait_seconds"] == 0.3 and metrics["request_wait_attempts"] == 2
        assert metrics["response_handling_seconds"] == 0.02 and metrics["response_handling_attempts"] == 1
        assert (metrics["compacted_contexts"], metrics["retained_contexts"],
                metrics["unmeasured_context_adjustments"], metrics["context_fallbacks"]) == (1, 1, 1, 1)
        assert metrics["total_reported_tokens"] == 11 and metrics["reported_token_attempts"] == 1
        operator = report(client, goal_id, OPERATOR)["latency"]
        assert operator["harness"]["total_reported_tokens"] == 52
        assert len(operator["model_inputs"]) == 3 and "turn_id" not in json.dumps(operator)

        ok(terminate(client, base, OPERATOR, goal_id, 1, "cancelled"))
        frozen = report(client, goal_id, OPERATOR)["latency"]
        def too_late():
            with queue.db:
                queue.runtime._event(turn, "model.input", occurred_at=timestamp, message_chars=4000)
                queue.runtime._event(turn, "model.context_compacted", occurred_at=timestamp,
                                     before_chars=1000, after_chars=1, reduced=True)
        client.portal.call(too_late)
        assert report(client, goal_id, OPERATOR)["latency"] == frozen


def test_operator_usage_reconciles_visible_and_other_team_turns_without_private_details(tmp_path):
    with TestClient(service(tmp_path, Acknowledge(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        source = assignment(client, base, "Usage")
        token = tokens[lead["member_id"]]
        goal_id = goal(client, base, token, source)["goal_id"]
        queue = scheduler(client)
        run_until_idle(client, queue)
        second = ok(client.post("/v1/teams", headers=auth(OPERATOR), json={
            "request_id": key(), "name": "Other",
            "roles": [{"role_id": name, "name": name, "prompt": "Act as " + name} for name in ("lead", "qa")]}))
        second_lead = second["members"][0]
        now = datetime.now(timezone.utc).isoformat()

        def seed():
            with queue.db:
                visible = queue.db.execute("""SELECT turn_id FROM scheduled_turns
                                          WHERE event_id=?""", (source["event_id"],)).fetchone()[0]

                def record(turn, usage):
                    queue.runtime._event(turn, "model.attempt", occurred_at=now, outcome="success",
                                         usage=usage, prompt="NEVER EXPOSE THIS")

                def private(member):
                    turn = queue.runtime.create_turn(member["session_id"], "CONFIDENTIAL")
                    queue.db.execute("UPDATE turns SET status='completed' WHERE id=?", (turn,))
                    return turn

                record(visible, {"total_tokens": 19})
                other = private(others[0])
                record(other, {"total_tokens": 23})
                record(other, {})
                record(private(second_lead), {"total_tokens": 9999})
                return other

        hidden_turn = client.portal.call(seed)
        latency = report(client, goal_id, OPERATOR)["latency"]
        assert latency["harness"]["total_reported_tokens"] == 19
        assert "team_usage" not in report(client, goal_id, token)["latency"]
        summary = latency["team_usage"]
        assert summary["all_member_turns"] == {
            "model_attempts": 3, "reported_token_attempts": 2, "total_reported_tokens": 42}
        assert summary["outside_visible_deliveries"] == {
            "model_attempts": 2, "reported_token_attempts": 1, "total_reported_tokens": 23}
        assert all(value not in json.dumps(latency) for value in [
            hidden_turn, "NEVER EXPOSE THIS", "CONFIDENTIAL", others[0]["session_id"]])
        ok(terminate(client, base, OPERATOR, goal_id, 1, "cancelled"))
        assert report(client, goal_id, OPERATOR)["latency"]["team_usage"] == summary

        def late_member_event():
            with queue.db:
                queue.runtime._event(hidden_turn, "model.attempt", occurred_at=now,
                                     outcome="success", usage={"total_tokens": 51})
        client.portal.call(late_member_event)
        assert report(client, goal_id, OPERATOR)["latency"]["team_usage"] == summary


def test_usage_gap_uses_only_reported_attempts_in_the_same_acl_scope(tmp_path):
    class Deliver:
        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            purpose = payload["delivery"]["purpose"]
            usage = {"total_tokens": 7} if purpose == "task.assigned" else (
                {"total_tokens": 11} if payload.get("review_request") else {"total_tokens": 3})
            model_request_context.get()["record_attempt"]({"attempt": 1, "status": "success", "usage": usage})
            if purpose == "task.assigned":
                return tool("submit_result", "submit", {**submission(version), "task_id": task})
            if payload.get("review_request"):
                sub = payload["review_request"]["submission"]
                return tool("review_result", "review", {**decision(), "task_id": task, "submission_id": sub["id"]})
            return {"role": "assistant", "content": "Noted"}

    with TestClient(service(tmp_path, Deliver(), Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal_id, task, version = build(client)
        run_until_idle(client, scheduler(client))
        metrics = report(client, goal_id, OPERATOR)["latency"]["harness"]
        assert metrics.get("accepted_task_reported_tokens") == 7
        assert metrics["accepted_task_reported_token_attempts"] == 1
        assert metrics["reported_tokens_outside_accepted_tasks"] == metrics["total_reported_tokens"] - 7
        own = report(client, goal_id, tokens[reviewer["member_id"]])["latency"]["harness"]
        assert own["accepted_task_reported_tokens"] == 11
        assert own["reported_tokens_outside_accepted_tasks"] is None
        assert own["outside_accepted_task_reported_token_attempts"] == 0


def test_validation_replan_and_environment_counts_recorded_events_only(tmp_path):
    with TestClient(service(tmp_path, Acknowledge(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        source = assignment(client, base, "Original")
        goal_id = goal(client, base, tokens[lead["member_id"]], source)["goal_id"]
        queue = scheduler(client)
        run_until_idle(client, queue)
        collaboration = client.app.state.collaboration

        def add_facts():
            db = queue.db
            with db:
                turn = db.execute("SELECT turn_id FROM scheduled_turns WHERE event_id=?",
                                  (source["event_id"],)).fetchone()[0]
                start = datetime.now(timezone.utc) - timedelta(seconds=10)
                def event(kind, elapsed, **data):
                    queue.runtime._event(turn, kind, occurred_at=(start+timedelta(seconds=elapsed)).isoformat(), **data)
                event("tool.timing", 0, name="run_validation", outcome="success", validation_mode="probe",
                      command_outcome="passed")
                event("tool.timing", 0, name="verify_package", outcome="success", validation_mode="test",
                      command_outcome="assertion_failed")
                event("tool.timing", 0, name="run_validation", outcome="success", command_outcome="passed")
                event("work.transition", 0, state="queued", reason="checkpoint")
                event("work.transition", 0, state="running", reason="nudged")
                event("work.transition", 1, state="waiting_environment", reason="checking_environment")
                event("environment.requested", 3, dependency="docker")
                event("work.transition", 3, state="waiting_environment", reason="waiting_environment")
                event("work.transition", 6, state="queued", reason="environment_restored")
                event("work.transition", 7, state="blocked", reason="exhausted")  # Not a replan.
                actor = collaboration.auth.member(others[0]["session_id"])
                notice = collaboration._create_message(base.split("/")[-1], actor, recipient=lead["member_id"],
                    text="Private replan notice", kind="progress", mentions=[], reply_to=None)
                db.execute("INSERT INTO message_goal_scopes VALUES (?,?)", (notice["message_id"], goal_id))
                collaboration._deliver(notice, [lead["session_id"]], "task.replan")
                # A persisted notification counts even before the Lead executes its delivery.
                return turn
        turn = client.portal.call(add_facts)
        own = report(client, goal_id, tokens[lead["member_id"]])["latency"]
        metrics = own["harness"]
        assert metrics.get("validation_modes") == {"probe": 1, "test": 1, "unknown": 1}
        assert [row.get("validation_mode") for row in own["tools"]] == ["probe", "test", None]
        assert metrics["checkpoint_extensions"] == metrics["automatic_nudges"] == 1
        assert metrics["recovery_attempts"] == metrics["manual_retries"] == 0
        assert metrics["environment_help_requests"] == 1
        assert metrics["environment_waits"] == 1
        assert metrics["environment_wait_seconds"] == 5
        assert metrics["environment_open_waits"] == 0
        assert metrics["replan_requests"] == 1
        outsider = report(client, goal_id, tokens[others[1]["member_id"]])["latency"]["harness"]
        assert outsider["replan_requests"] == 0 and outsider["environment_help_requests"] == 0
        assert outsider["environment_wait_seconds"] is None
        assert outsider["checkpoint_extensions"] == outsider["automatic_nudges"] == 0

        def start_open_wait():
            with queue.db:
                queue.runtime._event(turn, "work.transition", state="waiting_environment",
                                     occurred_at=datetime.now(timezone.utc).isoformat())
        client.portal.call(start_open_wait)
        assert report(client, goal_id, tokens[lead["member_id"]])["latency"]["harness"]["environment_open_waits"] == 1
        ok(terminate(client, base, OPERATOR, goal_id, 1, "cancelled"))
        frozen = report(client, goal_id, tokens[lead["member_id"]])["latency"]["harness"]
        assert frozen["environment_waits"] == 2 and frozen["environment_wait_seconds"] >= 5
        def late_resume():
            with queue.db:
                queue.runtime._event(turn, "work.transition", state="queued",
                                     occurred_at=datetime.now(timezone.utc).isoformat())
        client.portal.call(late_resume)
        assert report(client, goal_id, tokens[lead["member_id"]])["latency"]["harness"] == frozen


def test_manual_business_inputs_and_promotions_are_separate_and_frozen(tmp_path):
    with TestClient(service(tmp_path, Acknowledge(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        lead_token = tokens[lead["member_id"]]
        request = send(client, base, OPERATOR, request_id=key(), text="Original chat")
        question = ask(client, lead, key(), request["message_id"], "Clarify before assignment?")["question"]
        answer = send(client, base, OPERATOR, request_id=key(), reply_to=question["question_id"], text="Yes")
        send(client, base, OPERATOR, request_id=key(), reply_to=answer["message_id"], text="Change answer")
        source = ok(client.post(f"{base}/messages/{request['message_id']}/promote", headers=auth(OPERATOR)))
        goal_id = goal(client, base, lead_token, source)["goal_id"]
        send(client, base, OPERATOR, request_id=key(), kind="supplement", reply_to=source["message_id"], text="More")
        hidden = send(client, base, OPERATOR, request_id=key(), kind="supplement", reply_to=source["message_id"],
                      recipient_id=others[0]["member_id"], text="Private more")
        late = ask(client, others[0], key(), hidden["message_id"], "One more?")["question"]
        send(client, base, OPERATOR, request_id=key(), reply_to=source["message_id"], text="How is it going?")
        metrics = report(client, goal_id, OPERATOR)["latency"]["harness"]
        assert metrics.get("assignment_promotions") == 1
        assert metrics["operator_supplements"] == 2
        assert metrics["clarification_questions"] == 2
        assert metrics["clarification_answers"] == 1
        assert metrics["clarification_corrections"] == 1
        assert metrics["operator_corrections"] == 0 and metrics["manual_retries"] == 0
        assert metrics["authorization_requests"] == 0
        own = report(client, goal_id, lead_token)["latency"]["harness"]
        assert own["operator_supplements"] == 1 and own["clarification_questions"] == 1

        ok(terminate(client, base, OPERATOR, goal_id, 1, "cancelled"))
        frozen = report(client, goal_id, OPERATOR)["latency"]["harness"]
        send(client, base, OPERATOR, request_id=key(), reply_to=late["question_id"], text="Late answer")
        assert report(client, goal_id, OPERATOR)["latency"]["harness"] == frozen


def test_authorization_observes_bound_notices_without_reading_current_decision_after_cutoff(tmp_path):
    from types import SimpleNamespace

    from collaboration_runtime.git_approvals import GitApprovals
    from collaboration_runtime.local_auth import Principal, OPERATOR_ID

    with TestClient(service(tmp_path, Acknowledge(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        source = assignment(client, base, "Original")
        goal_id = goal(client, base, tokens[lead["member_id"]], source)["goal_id"]
        queue = scheduler(client)
        run_until_idle(client, queue)
        collaboration = client.app.state.collaboration

        def record_request():
            # Use the real optional table schema with a fixture executor that cannot push.
            GitApprovals(queue.runtime, collaboration, None, SimpleNamespace(task_branch_repository=None))
            with queue.db:
                turn = queue.db.execute("SELECT turn_id FROM scheduled_turns WHERE event_id=?",
                                        (source["event_id"],)).fetchone()[0]
                actor = collaboration.auth.member(lead["session_id"])
                notice = collaboration._create_message(base.split("/")[-1], actor, recipient=OPERATOR_ID,
                            text="Private authorization binding", kind="approval", mentions=[], reply_to=None)
                queue.db.execute("""INSERT INTO git_actions(action_id,approval_id,team_id,member_id,session_id,
                    turn_id,call_id,request_id,action,repository,ref,sha,target_identity,digest,status,notice_id)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (key(), key(), base.split("/")[-1], lead["member_id"], lead["session_id"],
                     turn, "call", "request", "push", "PRIVATE-REPO", "ref", "sha", "target", "digest",
                     "awaiting_approval", notice["message_id"]))
                return notice["message_id"]

        notice = client.portal.call(record_request)
        metrics = report(client, goal_id, OPERATOR)["latency"]["harness"]
        assert metrics.get("authorization_requests") == 1
        assert metrics["authorization_result_notices"] == 0
        assert "PRIVATE-REPO" not in json.dumps(metrics)
        assert report(client, goal_id, tokens[others[0]["member_id"]])["latency"]["harness"]["authorization_requests"] == 0
        def result_before_cutoff():
            with queue.db:
                collaboration._create_message(base.split("/")[-1], Principal(OPERATOR_ID), recipient=lead["member_id"],
                            text="Recorded approval outcome", kind="approval", mentions=[], reply_to=notice)
        client.portal.call(result_before_cutoff)
        assert report(client, goal_id, OPERATOR)["latency"]["harness"]["authorization_result_notices"] == 1
        ok(terminate(client, base, OPERATOR, goal_id, 1, "cancelled"))
        frozen = report(client, goal_id, OPERATOR)["latency"]["harness"]
        def late_result():
            with queue.db:
                queue.db.execute("UPDATE git_actions SET decision='approve',status='succeeded'")
                collaboration._create_message(base.split("/")[-1], Principal(OPERATOR_ID), recipient=lead["member_id"],
                            text="Private result", kind="approval", mentions=[], reply_to=notice)
        client.portal.call(late_result)
        assert report(client, goal_id, OPERATOR)["latency"]["harness"] == frozen


def test_explicit_nudges_are_distinct_from_manual_restart_and_plain_chat(tmp_path):
    with TestClient(service(tmp_path, Acknowledge(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        source = assignment(client, base, "Original")
        goal_id = goal(client, base, tokens[lead["member_id"]], source)["goal_id"]
        send(client, base, OPERATOR, request_id=key(), reply_to=source["message_id"], text="Any progress?")
        send(client, base, OPERATOR, request_id=key(), kind="nudge", text="Any progress?",
             recipient_id=lead["member_id"], reply_to=source["message_id"])
        queue = scheduler(client)
        run_until_idle(client, queue)

        def record_manual_retry():
            with queue.db:
                turn = queue.db.execute("SELECT turn_id FROM scheduled_turns WHERE event_id=?",
                                        (source["event_id"],)).fetchone()[0]
                queue.runtime._event(turn, "model.retry_requested", source="operator",
                                     occurred_at=datetime.now(timezone.utc).isoformat())
        client.portal.call(record_manual_retry)
        metrics = report(client, goal_id, OPERATOR)["latency"]["harness"]
        assert metrics["operator_nudges"] == metrics["manual_retries"] == 1
        assert metrics["operator_supplements"] == 0
        assert report(client, goal_id, tokens[others[0]["member_id"]])["latency"]["harness"]["operator_nudges"] == 0


def test_explicit_status_request_is_private_scoped_and_never_restarts_work(tmp_path):
    from test_collaboration import snapshot

    with TestClient(service(tmp_path, Acknowledge(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        source = assignment(client, base, "Original")
        goal_id = goal(client, base, tokens[lead["member_id"]], source)["goal_id"]
        args = {"kind": "nudge", "request_id": key(), "recipient_id": lead["member_id"],
                "text": "请说明进度", "reply_to": source["message_id"]}
        receipt = send(client, base, OPERATOR, **args)
        assert send(client, base, OPERATOR, **args) == receipt
        for change in ({"reply_to": None}, {"recipient_id": None}, {"recipient_id": others[0]["member_id"]}):
            assert client.post(base + "/messages", headers=auth(OPERATOR),
                               json={**args, "request_id": key(), **change}).status_code == 422
        forged = client.post(base + "/messages", headers=auth(tokens[others[0]["member_id"]]),
                             json={**args, "request_id": key()})
        assert forged.status_code == 403
        run_until_idle(client, scheduler(client))
        visible = snapshot(client, base, OPERATOR)
        replies = [m for m in visible["messages"] if m["reply_to"] == receipt["message_id"]]
        assert len(replies) == 1 and replies[0]["recipient_id"] == "local-operator"
        assert len(visible["goals"]) == 1
        metrics = report(client, goal_id, OPERATOR)["latency"]["harness"]
        assert metrics["operator_nudges"] == 1 and metrics["manual_retries"] == 0
        assert report(client, goal_id, tokens[others[0]["member_id"]])["latency"]["harness"]["operator_nudges"] == 0
        ok(terminate(client, base, OPERATOR, goal_id, 1, "cancelled"))
        assert client.post(base + "/messages", headers=auth(OPERATOR),
                           json={**args, "request_id": key()}).status_code == 409


def test_real_handoff_is_counted_once_from_an_acl_visible_origin_or_notice(tmp_path):
    from test_work_handoffs import TimedOut, exhaust_before_dispatch

    model = TimedOut()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal_id, model.task, model.version = build(client)
        queue = scheduler(client)
        exhaust_before_dispatch(client, queue)
        assert report(client, goal_id, OPERATOR)["latency"]["harness"]["replan_requests"] == 1
        for member in (lead, owner):
            assert report(client, goal_id, tokens[member["member_id"]])["latency"]["harness"]["replan_requests"] == 1
        assert report(client, goal_id, tokens[reviewer["member_id"]])["latency"]["harness"]["replan_requests"] == 0
        def lose_delivery():
            with queue.db:
                queue.db.execute("DELETE FROM message_deliveries WHERE purpose='task.replan'")
        client.portal.call(lose_delivery)
        assert report(client, goal_id, OPERATOR)["latency"]["harness"]["replan_requests"] == 1
        assert report(client, goal_id, tokens[lead["member_id"]])["latency"]["harness"]["replan_requests"] == 1
