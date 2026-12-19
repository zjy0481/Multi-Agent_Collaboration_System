"""Optional goal-level resource limits must survive a recovery and apply across roles."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import threading
import time
import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.resource_limits import GoalModelLimits
from test_collaboration import OPERATOR, ROOT, Sandbox, auth, setup_team
from test_goal_lifecycle import assignment, goal as register_goal, lifecycle, terminate
from test_harness_recovery import service
from test_delivery_priority import scheduler


def configure(monkeypatch, **limits):
    monkeypatch.setattr("collaboration_runtime.api.read_llm_config", lambda: {"runtime": limits})


class NeverCalled:
    async def complete(self, messages, tools):
        raise AssertionError("the model must not run after a budget pause")


def test_exhausted_goal_waits_for_operator_decision_instead_of_failing(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        lead_token = tokens[lead["member_id"]]
        source = assignment(client, base, "Wait for a budget decision")
        registered = register_goal(client, base, lead_token, source)
        queue = scheduler(client)
        claimed = client.portal.call(queue._claim_one)
        assert claimed is not None and claimed[0] == lead["session_id"]
        turn_id = claimed[1]
        runtime = client.app.state.runtime

        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False

        state = lifecycle(client, base, lead_token, registered["goal_id"])
        assert state["goal"]["status"] == "active" and state["terminal"] is None
        requests = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        assert [set(item) for item in requests] == [{"pause_id", "source_message_id", "reason"}]
        assert requests[0]["source_message_id"] == source["message_id"]
        assert "上限" in requests[0]["reason"]


def claim_assignment(client, base, lead, tokens, text="Goal budget", *, register=True):
    source = assignment(client, base, text)
    registered = register_goal(client, base, tokens[lead["member_id"]], source) if register else None
    queue = scheduler(client)
    claimed = client.portal.call(queue._claim_one)
    assert claimed is not None and claimed[0] == lead["session_id"]
    return source, registered, claimed[1], queue


def db_rows(client, query, params=()):
    return client.portal.call(lambda: [
        dict(row) for row in client.app.state.runtime.db.execute(query, params)
    ])


def decide(client, base, pause_id, decision, token=OPERATOR):
    return client.post(
        f"{base}/budget-requests/{pause_id}/decision",
        headers=auth(token),
        json={"decision": decision},
    )


def synthetic_turn(client, session_id, source_id):
    runtime = client.app.state.runtime

    def create():
        with runtime.db:
            turn_id = runtime.create_turn(
                session_id, json.dumps({"message": {"id": source_id, "kind": "assignment"}}),
            )
            runtime.db.execute("""
                INSERT INTO work_recovery
                (turn_id, source_id, session_id, generation, attempts, state, reason, updated_at)
                VALUES (?, ?, ?, 1, 0, 'running', 'started', ?)
            """, (turn_id, source_id, session_id, time.time()))
        return turn_id

    return client.portal.call(create)


def test_continue_adds_exactly_one_round_and_duplicate_is_idempotent(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        source, _, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        request, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]

        assert decide(client, base, request["pause_id"], "continue",
                      tokens[lead["member_id"]]).status_code == 403
        assert client.post(
            f"{base}/budget-requests/{request['pause_id']}/decision",
            headers=auth(OPERATOR), json={"decision": "later"},
        ).status_code == 422

        with ThreadPoolExecutor(max_workers=4) as workers:
            attempts = [workers.submit(decide, client, base, request["pause_id"], "continue")
                        for _ in range(4)]
            responses = [attempt.result() for attempt in attempts]
        assert all(response.status_code == 200 for response in responses)
        assert all(response.json() == responses[0].json() for response in responses)
        assert responses[0].json()["status"] == "continued"

        assert db_rows(client, "SELECT decision FROM goal_budget_pauses") == [
            {"decision": "continue"}
        ]
        assert "budget_requests" not in client.get(
            f"{base}/activity", headers=auth(OPERATOR)).json()

        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        pauses = db_rows(client, "SELECT pause_id, decision, reason FROM goal_budget_pauses ORDER BY rowid")
        assert [p["decision"] for p in pauses] == ["continue", None]
        assert pauses[0]["pause_id"] != pauses[1]["pause_id"]
        assert db_rows(client, """
            SELECT COUNT(*) AS count FROM events WHERE type = 'model.admitted'
        """)[0]["count"] == 2


def test_stop_reuses_goal_cancellation_and_blocks_further_quota(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        source, registered, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        request, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]

        stopped = decide(client, base, request["pause_id"], "stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["status"] == "cancelled"
        assert stopped.json()["goal_id"] == registered["goal_id"]
        state = lifecycle(client, base, tokens[lead["member_id"]], registered["goal_id"])
        assert state["goal"]["status"] == "cancelled"
        assert (state["terminal"]["outcome"], state["terminal"]["actor_kind"]) == ("cancelled", "user")

        replay = decide(client, base, request["pause_id"], "stop")
        assert replay.status_code == 200 and replay.json() == stopped.json()
        assert db_rows(client, """
            SELECT COUNT(*) AS count FROM goal_terminal_facts WHERE source_message_id = ?
        """, (source["message_id"],))[0]["count"] == 1
        conflict = decide(client, base, request["pause_id"], "continue")
        assert conflict.status_code == 409
        assert "budget_requests" not in client.get(
            f"{base}/activity", headers=auth(OPERATOR)).json()
        assert db_rows(client, "SELECT decision FROM goal_budget_pauses") == [
            {"decision": "stop"}
        ]
        assert db_rows(client, """
            SELECT COUNT(*) AS count FROM events WHERE type = 'model.admitted'
        """)[0]["count"] == 1


def test_stop_before_registration_uses_existing_assignment_cancellation(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        source, _, turn_id, _ = claim_assignment(client, base, lead, tokens, register=False)
        runtime = client.app.state.runtime
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        request, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]

        stopped = decide(client, base, request["pause_id"], "stop")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["status"] == "cancelled" and stopped.json()["goal_id"] is None
        terminal = client.get(
            f"{base}/assignments/{source['message_id']}/lifecycle",
            headers=auth(OPERATOR),
        ).json()["terminal"]
        assert (terminal["outcome"], terminal["actor_kind"]) == ("cancelled", "user")
        registered = client.post(f"{base}/goals", headers=auth(tokens[lead["member_id"]]), json={
            "request_id": "register-after-stop", "source_message_id": source["message_id"],
        })
        assert registered.status_code == 409
        replay = decide(client, base, request["pause_id"], "stop")
        assert replay.status_code == 200 and replay.json() == stopped.json()


def test_cancellation_closes_pending_pause_and_rejects_stale_continue(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        source, registered, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        request, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]

        cancelled = terminate(
            client, base, OPERATOR, registered["goal_id"], 1, "cancelled",
            reason="用户撤回本目标",
        )
        assert cancelled.is_success
        assert db_rows(client, "SELECT decision FROM goal_budget_pauses") == [
            {"decision": "cancelled"}
        ]
        assert client.portal.call(
            runtime.model_limits.paused, runtime.db, source["message_id"],
        ) is False
        assert "budget_requests" not in client.get(
            f"{base}/activity", headers=auth(OPERATOR)).json()
        assert decide(client, base, request["pause_id"], "continue").status_code == 409
        assert db_rows(client, """
            SELECT COUNT(*) AS count FROM goal_budget_pauses WHERE decision = 'continue'
        """)[0]["count"] == 0
        assert db_rows(client, """
            SELECT COUNT(*) AS count FROM events WHERE type = 'model.admitted'
        """)[0]["count"] == 1


def test_deadline_expires_pause_without_granting_extra_quota(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        source, registered, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        request, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        past = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()

        def expire_deadline():
            with runtime.db:
                runtime.db.execute("""
                    INSERT INTO goal_deadlines(goal_id, deadline_at, source, configured_seconds)
                    VALUES (?, ?, 'host_policy', 1.0)
                    ON CONFLICT(goal_id) DO UPDATE SET deadline_at = excluded.deadline_at
                """, (registered["goal_id"], past))
        client.portal.call(expire_deadline)

        assert "budget_requests" not in client.get(
            f"{base}/activity", headers=auth(OPERATOR)).json()
        assert decide(client, base, request["pause_id"], "continue").status_code == 409
        assert db_rows(client, """
            SELECT COUNT(*) AS count FROM goal_budget_pauses WHERE decision = 'continue'
        """)[0]["count"] == 0
        client.portal.call(client.app.state.goal_lifecycle.expire_due_goals)
        state = lifecycle(client, base, tokens[lead["member_id"]], registered["goal_id"])
        assert (state["goal"]["status"], state["terminal"]["outcome"]) == ("timed_out", "timed_out")
        assert db_rows(client, "SELECT decision FROM goal_budget_pauses") == [
            {"decision": "expired"}
        ]
        assert client.portal.call(
            runtime.model_limits.paused, runtime.db, source["message_id"],
        ) is False


def test_budget_request_is_team_scoped_and_survives_restart(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        source, _, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        request, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]

        roster = (ROOT / "test samples" / "scenario_1_software_engineering 2" /
                  "01_role_initialization.md").read_text(encoding="utf-8")
        other = client.post("/v1/teams", headers=auth(OPERATOR), json={
            "request_id": "other-budget-team", "roster": roster,
        })
        assert other.status_code == 201
        other_base = f"/v1/teams/{other.json()['team_id']}"
        assert "budget_requests" not in client.get(
            f"{other_base}/activity", headers=auth(OPERATOR)).json()
        assert decide(client, other_base, request["pause_id"], "continue").status_code == 404
        assert db_rows(client, "SELECT decision FROM goal_budget_pauses") == [{"decision": None}]

    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as restarted:
        restored, = restarted.get(
            f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        assert restored == request
        response = decide(restarted, base, request["pause_id"], "continue")
        assert response.status_code == 200
        runtime = restarted.app.state.runtime
        assert restarted.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert restarted.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False


def test_pre_registration_requests_are_isolated_and_continue_before_goal_registration(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        source_a, _, turn_a, _ = claim_assignment(
            client, base, lead, tokens, "First pre-registration budget", register=False,
        )
        source_b = assignment(client, base, "Second pre-registration budget")
        turn_b = synthetic_turn(client, others[0]["session_id"], source_b["message_id"])
        runtime = client.app.state.runtime

        assert client.portal.call(runtime.model_limits.admit, runtime, turn_a, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_a, None) is False
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_b, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_b, None) is False
        requests = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        assert {item["source_message_id"] for item in requests} == {
            source_a["message_id"], source_b["message_id"],
        }
        first = next(item for item in requests if item["source_message_id"] == source_a["message_id"])
        assert decide(client, base, first["pause_id"], "continue").status_code == 200
        remaining = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        assert [item["source_message_id"] for item in remaining] == [source_b["message_id"]]
        registered = register_goal(client, base, tokens[lead["member_id"]], source_a)
        assert registered["status"] == "active"
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_a, None) is True


def test_queued_goal_activation_keeps_same_source_budget_rounds(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        lead_token = tokens[lead["member_id"]]
        first = register_goal(
            client, base, lead_token, assignment(client, base, "Active goal first"),
        )
        queued_source = assignment(client, base, "Queued goal source")
        queued = register_goal(client, base, lead_token, queued_source)
        assert queued["status"] == "queued"
        queued_turn = synthetic_turn(client, lead["session_id"], queued_source["message_id"])
        runtime = client.app.state.runtime
        assert client.portal.call(runtime.model_limits.admit, runtime, queued_turn, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, queued_turn, None) is False
        request, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        assert request["source_message_id"] == queued_source["message_id"]
        assert decide(client, base, request["pause_id"], "continue").status_code == 200
        assert terminate(
            client, base, OPERATOR, first["goal_id"], 1, "cancelled",
        ).is_success
        activated = client.post(
            f"{base}/goals/{queued['goal_id']}/activate", headers=auth(lead_token),
            json={"request_id": "activate-queued-budget", "expected_revision": 1},
        )
        assert activated.status_code == 201
        assert client.portal.call(runtime.model_limits.admit, runtime, queued_turn, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, queued_turn, None) is False
        pauses = db_rows(client, """
            SELECT decision FROM goal_budget_pauses WHERE source_id = ? ORDER BY rowid
        """, (queued_source["message_id"],))
        assert [row["decision"] for row in pauses] == ["continue", None]


def test_cross_role_concurrent_admission_creates_only_one_pending_pause(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=2)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, others, _ = setup_team(client)
        source = assignment(client, base, "Concurrent shared budget")
        turns = [
            synthetic_turn(client, lead["session_id"], source["message_id"]),
            synthetic_turn(client, others[0]["session_id"], source["message_id"]),
        ]
        limits = client.app.state.runtime.model_limits
        database = str(tmp_path / "runtime.sqlite3")

        class ConnectionRuntime:
            def __init__(self, db):
                self.db = db

            def _event(self, turn_id, event_type, **payload):
                self.db.execute(
                    "INSERT INTO events(turn_id, type, payload) VALUES (?, ?, ?)",
                    (turn_id, event_type, json.dumps(payload, ensure_ascii=False)),
                )

        def wave():
            barrier = threading.Barrier(4)

            def one(index):
                conn = sqlite3.connect(database, timeout=15)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout = 15000")
                try:
                    barrier.wait()
                    return limits.admit(
                        ConnectionRuntime(conn), turns[index % len(turns)], None,
                    )
                finally:
                    conn.close()

            with ThreadPoolExecutor(max_workers=4) as workers:
                return [item.result() for item in [workers.submit(one, i) for i in range(4)]]

        first = wave()
        assert sorted(first) == [False, False, True, True]
        assert db_rows(client, """
            SELECT COUNT(*) AS count FROM events WHERE type = 'model.admitted'
        """)[0]["count"] == 2
        assert db_rows(client, """
            SELECT COUNT(*) AS count FROM goal_budget_pauses WHERE decision IS NULL
        """)[0]["count"] == 1
        request, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        assert decide(client, base, request["pause_id"], "continue").status_code == 200

        second = wave()
        assert sorted(second) == [False, False, True, True]
        assert db_rows(client, """
            SELECT COUNT(*) AS count FROM events WHERE type = 'model.admitted'
        """)[0]["count"] == 4
        pauses = db_rows(client, """
            SELECT decision FROM goal_budget_pauses ORDER BY rowid
        """)
        assert [row["decision"] for row in pauses] == ["continue", None]


def add_goal_event(client, turn_id, event_type, **payload):
    runtime = client.app.state.runtime

    def write():
        with runtime.db:
            runtime._event(turn_id, event_type, **payload)
    client.portal.call(write)


def test_seconds_limit_counts_persisted_model_timing_once_and_hides_payload(tmp_path, monkeypatch):
    configure(monkeypatch)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        source, _, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        runtime.model_limits = GoalModelLimits(seconds=0.5)

        add_goal_event(client, turn_id, "model.timing", duration_ms=300,
                       secret="TOP-SECRET-TIMING")
        add_goal_event(client, turn_id, "model.attempt", duration_ms=300,
                       usage={"total_tokens": 5}, secret="TOP-SECRET-ATTEMPT")
        add_goal_event(client, turn_id, "model.timing", duration_ms=-10_000)
        add_goal_event(client, turn_id, "model.timing", duration_ms="TOP-SECRET-TEXT")
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True

        add_goal_event(client, turn_id, "model.timing", duration_ms=200,
                       secret="TOP-SECRET-REASON")
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        activity = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()
        request, = activity["budget_requests"]
        assert "0.5 秒" in request["reason"] and "上限" in request["reason"]
        assert "TOP-SECRET" not in json.dumps(activity, ensure_ascii=False)
        assert decide(client, base, request["pause_id"], "continue").status_code == 200

        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        add_goal_event(client, turn_id, "model.timing", duration_ms=500)
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        second, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        assert "1 秒" in second["reason"] and "上限" in second["reason"]
        assert db_rows(client, """
            SELECT decision FROM goal_budget_pauses ORDER BY rowid
        """) == [{"decision": "continue"}, {"decision": None}]


def test_token_limit_pauses_and_continue_adds_a_round_without_leaking_usage(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_reported_tokens=27)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        source, _, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        add_goal_event(client, turn_id, "model.attempt", outcome="success",
                       usage={"total_tokens": 27, "secret": "TOP-SECRET-TOKENS"})
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        activity = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()
        request, = activity["budget_requests"]
        assert "27 token" in request["reason"] and "上限" in request["reason"]
        assert "TOP-SECRET" not in json.dumps(activity, ensure_ascii=False)
        assert decide(client, base, request["pause_id"], "continue").status_code == 200
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        add_goal_event(client, turn_id, "model.attempt", outcome="success",
                       usage={"total_tokens": 27})
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        second, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        assert "54 token" in second["reason"]


def test_stop_receipt_survives_restart_without_repeating_cancellation(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        _, registered, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        pause, = db_rows(client, "SELECT pause_id FROM goal_budget_pauses")
        receipt = decide(client, base, pause["pause_id"], "stop").json()

    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as restarted:
        state = lifecycle(restarted, base, tokens[lead["member_id"]], registered["goal_id"])
        assert (state["goal"]["status"], state["terminal"]["outcome"]) == ("cancelled", "cancelled")
        assert decide(restarted, base, pause["pause_id"], "stop").json() == receipt
        assert db_rows(restarted, "SELECT outcome FROM goal_terminal_facts") == [{"outcome": "cancelled"}]
        assert "budget_requests" not in restarted.get(
            f"{base}/activity", headers=auth(OPERATOR)).json()


@pytest.mark.parametrize("value", [0, -1, True, float("inf"), float("nan"), "1"])
def test_invalid_goal_model_seconds_are_rejected(value):
    with pytest.raises(ValueError, match="max_goal_model_seconds"):
        GoalModelLimits(seconds=value)


def test_initialize_creates_budget_table_before_collaboration_tables():
    db = sqlite3.connect(":memory:")
    db.execute("PRAGMA foreign_keys = ON")
    GoalModelLimits(seconds=1).initialize(db)
    GoalModelLimits(seconds=1).initialize(db)
    columns = {row[1]: row for row in db.execute("PRAGMA table_info(goal_budget_pauses)")}
    assert {"pause_id", "team_id", "source_id", "reason", "decision"} <= set(columns)
    db.close()


@pytest.mark.parametrize("name,value", [
    ("max_goal_model_decisions", -1),
    ("max_goal_model_decisions", True),
    ("max_goal_reported_tokens", 0),
    ("max_goal_reported_tokens", 0.5),
])
def test_invalid_integer_limits_fail_at_startup(tmp_path, monkeypatch, name, value):
    configure(monkeypatch, **{name: value})
    with pytest.raises(ValueError, match=name + " must be a positive integer"):
        with TestClient(service(tmp_path, NeverCalled(), Sandbox())):
            pytest.fail("invalid limit was accepted")


@pytest.mark.parametrize("value", [0, -1, True, float("inf"), float("nan"), "1"])
def test_invalid_seconds_fail_at_startup(tmp_path, monkeypatch, value):
    configure(monkeypatch, max_goal_model_seconds=value)
    with pytest.raises(ValueError, match="max_goal_model_seconds must be a positive finite number"):
        with TestClient(service(tmp_path, NeverCalled(), Sandbox())):
            pytest.fail("invalid seconds limit was accepted")


def test_api_wires_max_goal_model_seconds_and_pauses_at_cap(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_seconds=0.5)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        assert client.app.state.runtime.model_limits.seconds == 0.5
        base, lead, _, tokens = setup_team(client)
        _, _, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        add_goal_event(client, turn_id, "model.timing", duration_ms=500)
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        reason = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()[
            "budget_requests"
        ][0]["reason"]
        assert "0.5 秒" in reason


def test_large_reported_tokens_use_total_without_sqlite_overflow(tmp_path, monkeypatch):
    configure(monkeypatch)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        _, _, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        runtime.model_limits = GoalModelLimits(reported_tokens=2**62)
        add_goal_event(client, turn_id, "model.attempt", usage={"total_tokens": 2**62})
        add_goal_event(client, turn_id, "model.attempt", usage={"total_tokens": 2**62})
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        reason = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()[
            "budget_requests"
        ][0]["reason"]
        assert f"{2**62} token" in reason


def test_missing_goal_deadlines_table_is_compatible_with_activity_and_decision(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        _, _, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False

        def drop_deadlines():
            with runtime.db:
                runtime.db.execute("DROP TABLE goal_deadlines")
        client.portal.call(drop_deadlines)
        request, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        assert decide(client, base, request["pause_id"], "continue").status_code == 200


def test_pending_pause_still_blocks_when_limits_are_disabled_on_restart(tmp_path, monkeypatch):
    configure(monkeypatch, max_goal_model_decisions=1)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        _, _, turn_id, _ = claim_assignment(client, base, lead, tokens)
        runtime = client.app.state.runtime
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is True
        assert client.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        request, = client.get(f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]

    configure(monkeypatch)
    with TestClient(service(tmp_path, NeverCalled(), Sandbox())) as restarted:
        runtime = restarted.app.state.runtime
        assert runtime.model_limits.decisions is None
        assert restarted.portal.call(runtime.model_limits.admit, runtime, turn_id, None) is False
        restored, = restarted.get(
            f"{base}/activity", headers=auth(OPERATOR)).json()["budget_requests"]
        assert restored == request
