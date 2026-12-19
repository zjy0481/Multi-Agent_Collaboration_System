"""Recovery credits are split by purpose and survive waits, restarts and replays."""
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import ModelUnavailable
from collaboration_runtime.validation_tools import ASSERTION_PREFIX, validation_receipt
from test_collaboration import OPERATOR, auth, send, snapshot
from test_delegation import context, key, ok, terms
from test_delivery_priority import scheduler
from test_harness_recovery import build, due, run_until_idle, service
from test_scheduler import current_delivery, tool
from test_task_results import decision, register, submission
from test_workspace import MemorySandbox


class ValidationSandbox(MemorySandbox):
    def __init__(self):
        super().__init__()
        self.validation_passed = True

    def run_validation(self, workspace_id, *, inputs, manifest, package, command, mode, browser,
                       assertion_ids, expected_exit_codes):
        total = len(assertion_ids)
        passed = total if self.validation_passed else 0
        report = {
            "total": total,
            "passed": passed,
            "failed": total - passed,
            "assertions": [{"id": item, "passed": self.validation_passed} for item in assertion_ids],
        }
        result = {
            "execution_status": "exited",
            "process_started": True,
            "timed_out": False,
            "stdout": ASSERTION_PREFIX + json.dumps(report),
            "stderr": "",
            "exit_code": 0 if self.validation_passed else 1,
            "inputs_verified": True,
            "inputs_unchanged": True,
        }
        return validation_receipt(
            result,
            inputs=manifest,
            package=package,
            command=command,
            mode=mode,
            assertion_ids=assertion_ids,
            expected_exit_codes=expected_exit_codes,
            image="fixture",
            timeout=70,
        )


class Scripted:
    """One model decision per call; invocation failures are not retried internally."""

    def __init__(self, actions, sandbox):
        self.actions = list(actions)
        self.sandbox = sandbox
        self.calls = 0
        self.reviews = 0
        self.task = None
        self.version = None
        self.reviewer = None

    def _owner_action(self, action, number, payload):
        if action == "timeout":
            raise ModelUnavailable("model request timed out")
        if action == "list":
            return tool("list_artifacts", f"list-{number}", {})
        if action == "create":
            return tool("create_file", f"create-{number}", {
                "path": "work.txt", "content": "fixed",
            })
        if action == "same_edit":
            return tool("update_file", f"edit-{number}", {
                "path": "work.txt", "content": "fixed",
            })
        if action == "publish":
            return tool("publish_artifact", f"publish-{number}", {
                "path": "work.txt", "reader_session_ids": [self.reviewer],
            })
        if action == "check":
            return tool("run_command", f"check-{number}", {"command": "test -s work.txt"})
        if action == "verify":
            self.sandbox.validation_passed = True
            return tool("run_validation", f"verify-{number}", {
                "command": "python3 check.py",
                "mode": "test",
                "inputs": [],
                "assertion_ids": ["criterion"],
            })
        if action == "finding":
            self.sandbox.validation_passed = False
            return tool("run_validation", f"finding-{number}", {
                "command": "python3 check.py",
                "mode": "test",
                "inputs": [],
                "assertion_ids": ["criterion"],
            })
        if action == "progress":
            return tool("send_message", f"progress-{number}", {
                "kind": "progress",
                "request_id": key(),
                "text": f"still working {number}",
            })
        if action == "command":
            return tool("run_command", f"command-{number}", {
                "command": f"python -c \"print({number})\"",
            })
        if action == "ask":
            return tool("ask_human", f"ask-{number}", {
                "source_message_id": payload["task"]["source_message_id"],
                "text": "继续执行吗？",
            })
        if action == "submit":
            return tool("submit_result", f"submit-{number}", {
                **submission(self.version),
                "task_id": self.task,
            })
        if action == "done":
            return {"role": "assistant", "content": "Done"}
        raise AssertionError(f"unknown scripted action: {action}")

    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        delivery = payload["delivery"]
        if payload.get("review_request"):
            self.reviews += 1
            sub = payload["review_request"]["submission"]
            return tool("review_result", f"review-{self.reviews}", {
                **decision(),
                "task_id": sub["task_id"],
                "submission_id": sub["id"],
            })
        purpose = payload.get("work_purpose", delivery["purpose"])
        if purpose == "task.assigned":
            number = self.calls
            self.calls += 1
            assert number < len(self.actions), f"unexpected model decision #{number + 1}"
            return self._owner_action(self.actions[number], number + 1, payload)
        return {"role": "assistant", "content": "Noted"}


def rows(client, queue, query, params=()):
    return client.portal.call(
        lambda: [dict(row) for row in queue.db.execute(query, params)],
    )


def owner_attempts(client, queue):
    row, = rows(client, queue, """
        SELECT MAX(attempts) AS attempts FROM work_recovery
        WHERE json_extract(action_key, '$[1]')='owner'
    """)
    return row["attempts"] or 0


def owner_turn(client, queue, owner):
    row, = rows(client, queue, """
        SELECT turn_id FROM scheduled_turns
        WHERE session_id=? AND purpose='task.assigned'
    """, (owner["session_id"],))
    return row["turn_id"]


def recover(client, queue, rounds):
    for _ in range(rounds):
        due(client, queue, sweep=True)
        run_until_idle(client, queue)


def setup(client, model, sandbox):
    base, lead, owner, reviewer, tokens, goal, task, version = build(client)
    model.task, model.version, model.reviewer = task, version, reviewer["session_id"]
    actor = client.portal.call(client.app.state.workspace.actor, owner["session_id"])
    sandbox.prepare(actor.workspace_id)
    return base, lead, owner, reviewer, tokens, goal, task, version


def accepted(client, base, owner, tokens, task):
    response = client.get(f"{base}/tasks/{task}", headers=auth(tokens[owner["member_id"]]))
    return ok(response)["status"] == "accepted"


def retry_sources(client, queue):
    return rows(client, queue, """
        SELECT json_extract(e.payload, '$.source') AS source
        FROM events e JOIN scheduled_turns s USING(turn_id)
        WHERE s.purpose='task.assigned' AND e.type='model.retry_requested'
        ORDER BY e.seq
    """)


def handoffs(client, queue):
    return len(rows(client, queue, "SELECT outcome FROM work_handoffs"))


def test_no4_interleaved_successes_and_timeouts_finish_within_four_recoveries(tmp_path):
    sandbox = ValidationSandbox()
    model = Scripted([
        "list", "timeout",
        "list", "timeout",
        "timeout",
        "list", "timeout",
        "submit",
    ], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, _, owner, _, tokens, _, task, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        recover(client, queue, 4)
        assert model.calls == 8
        assert accepted(client, base, owner, tokens, task)
        assert [item["source"] for item in retry_sources(client, queue)] == ["recovery"] * 4
        assert owner_attempts(client, queue) == 4
        assert handoffs(client, queue) == 0


def test_three_consecutive_timeouts_at_the_same_step_hand_off(tmp_path):
    sandbox = ValidationSandbox()
    model = Scripted(["timeout"] * 6, sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        _, _, owner, _, _, _, _, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        recover(client, queue, 4)
        assert model.calls == 3
        assert owner_attempts(client, queue) == 2
        assert handoffs(client, queue) == 1


@pytest.mark.parametrize("waste", ["list", "progress", "command"])
def test_unproductive_actions_do_not_refresh_the_recovery_budget(tmp_path, waste):
    sandbox = ValidationSandbox()
    model = Scripted([
        "timeout",
        waste, "timeout",
        waste, "timeout",
        waste, "timeout",
        waste, "timeout",
    ], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        _, _, _, _, _, _, _, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        recover(client, queue, 5)
        assert model.calls == 9
        assert owner_attempts(client, queue) == 4
        assert handoffs(client, queue) == 1


def test_new_deduplicated_evidence_refreshes_the_no_progress_budget(tmp_path):
    sandbox = ValidationSandbox()
    model = Scripted([
        "timeout",
        "list", "timeout",
        "list", "timeout",
        "list", "timeout",
        "create", "verify", "timeout",
        "list", "timeout",
        "list", "timeout",
        "list", "timeout",
        "submit",
    ], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, _, owner, _, tokens, _, task, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        recover(client, queue, 8)
        assert model.calls == 17
        assert owner_attempts(client, queue) == 8
        assert accepted(client, base, owner, tokens, task)
        assert handoffs(client, queue) == 0
        assert len(rows(client, queue, """
            SELECT type FROM events WHERE type='work.progress'
              AND json_extract(payload, '$.kind')='verified'
        """)) == 1


def test_bare_edit_is_only_a_candidate_and_does_not_refresh(tmp_path):
    sandbox = ValidationSandbox()
    model = Scripted([
        "timeout",
        "list", "timeout",
        "list", "timeout",
        "list", "timeout",
        "create", "timeout",
    ], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        _, _, _, _, _, _, _, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        recover(client, queue, 5)
        assert model.calls == 9
        assert owner_attempts(client, queue) == 4
        assert handoffs(client, queue) == 1
        assert rows(client, queue, "SELECT kind FROM work_evidence ORDER BY kind") == [{"kind": "edit"}]


def test_duplicate_publication_does_not_refresh_the_budget(tmp_path):
    sandbox = ValidationSandbox()
    model = Scripted([
        "create", "publish", "timeout",
        "list", "timeout",
        "list", "timeout",
        "list", "timeout",
        "publish", "timeout",
    ], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        _, _, _, _, _, _, _, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        recover(client, queue, 5)
        assert model.calls == 11
        assert owner_attempts(client, queue) == 4
        assert handoffs(client, queue) == 1
        assert rows(client, queue, """
            SELECT kind FROM work_evidence ORDER BY rowid
        """) == [{"kind": "edit"}, {"kind": "publication"}]


def test_manual_retry_shares_the_no_progress_budget_and_cannot_bypass_it(tmp_path):
    sandbox = ValidationSandbox()
    model = Scripted([
        "timeout",
        "list", "timeout",
        "list", "timeout",
        "list", "timeout",
        "list", "timeout",
    ], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        _, _, owner, _, _, _, _, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        endpoint = f"/v1/sessions/{owner['session_id']}/turns/{owner_turn(client, queue, owner)}/retry"
        for _ in range(4):
            assert client.post(endpoint, headers=auth(OPERATOR)).status_code == 202
            run_until_idle(client, queue)
        assert model.calls == 9
        assert owner_attempts(client, queue) == 4
        assert handoffs(client, queue) == 1
        assert client.post(endpoint, headers=auth(OPERATOR)).status_code == 409


def test_waiting_for_an_answer_and_restart_do_not_refresh_the_budget(tmp_path):
    sandbox = ValidationSandbox()
    model = Scripted([
        "timeout",
        "list", "timeout",
        "ask",
        "timeout",
        "list", "timeout",
        "list", "timeout",
    ], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, _, owner, _, _, _, _, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        recover(client, queue, 2)
        question, = snapshot(client, base, OPERATOR)["questions"]
        assert model.calls == 4
        assert owner_attempts(client, queue) == 2
        question_id = question["question_id"]

    with TestClient(service(tmp_path, model, sandbox)) as client:
        send(client, base, OPERATOR, request_id=key(), text="继续", reply_to=question_id)
        queue = scheduler(client)
        run_until_idle(client, queue)
        recover(client, queue, 2)
        assert model.calls == 9
        assert owner_attempts(client, queue) == 4
        assert handoffs(client, queue) == 1


def test_legacy_database_with_attempts_one_gets_only_the_old_remaining_retry(tmp_path):
    sandbox = ValidationSandbox()
    model = Scripted(["timeout", "timeout", "submit"], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        _, _, owner, _, _, _, _, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.calls == 1

        def as_legacy():
            with queue.db:
                queue.db.execute("DROP TABLE IF EXISTS work_recovery_budget")
                queue.db.execute("""
                    UPDATE work_recovery SET attempts=1, state='retrying',
                           reason='transient', next_at=0
                    WHERE json_extract(action_key, '$[1]')='owner'
                """)
        client.portal.call(as_legacy)

    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.calls == 2
        assert owner_attempts(client, queue) == 2
        assert handoffs(client, queue) == 1


def test_legacy_database_with_attempts_two_stays_exhausted(tmp_path):
    sandbox = ValidationSandbox()
    model = Scripted(["timeout", "timeout"], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        _, _, owner, _, _, _, _, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.calls == 1

        def as_legacy():
            with queue.db:
                queue.db.execute("DROP TABLE IF EXISTS work_recovery_budget")
                queue.db.execute("""
                    UPDATE work_recovery SET attempts=2, state='retrying',
                           reason='transient', next_at=0
                    WHERE json_extract(action_key, '$[1]')='owner'
                """)
        client.portal.call(as_legacy)

    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.calls == 1
        assert owner_attempts(client, queue) == 2
        assert handoffs(client, queue) == 1


def test_evidence_refresh_keeps_consecutive_failure_count_independent(tmp_path):
    sandbox = ValidationSandbox()
    model = Scripted(["timeout", "timeout"], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        _, _, owner, _, _, _, _, _ = setup(client, model, sandbox)
        queue = scheduler(client)
        run_until_idle(client, queue)
        recover(client, queue, 1)
        assert model.calls == 2

        def budget_row():
            return dict(queue.db.execute("""
                SELECT failure_count, recovery_count FROM work_recovery_budget
                WHERE json_extract(action_key, '$[1]')='owner'
            """).fetchone())

        before = client.portal.call(budget_row)
        assert before == {"failure_count": 2, "recovery_count": 1}
        turn_id = owner_turn(client, queue, owner)
        client.portal.call(lambda: queue.runtime.recovery.budgets.note_evidence(
            turn_id, "verified",
        ))
        assert client.portal.call(budget_row) == {
            "failure_count": 2, "recovery_count": 0,
        }


def test_retry_delay_uses_consecutive_failures_and_preserves_other_limits(
        tmp_path, monkeypatch):
    monkeypatch.setattr("collaboration_runtime.recovery.random.uniform", lambda *_: 1.0)
    sandbox = ValidationSandbox()
    model = Scripted(["timeout", "list", "done", "timeout", "timeout"], sandbox)
    with TestClient(service(tmp_path, model, sandbox)) as client:
        setup(client, model, sandbox)
        queue = scheduler(client)

        def delay():
            row = queue.db.execute("""
                SELECT state, attempts, next_at, updated_at FROM work_recovery
                WHERE json_extract(action_key, '$[1]')='owner'
            """).fetchone()
            assert row["state"] == "retrying"
            return row["next_at"] - row["updated_at"]

        run_until_idle(client, queue)
        assert client.portal.call(delay) == pytest.approx(2)

        recover(client, queue, 1)
        # Non-model recovery keeps its cumulative-attempt backoff.
        assert client.portal.call(delay) == pytest.approx(4)

        recover(client, queue, 1)
        # A complete decision reset the failure streak even though attempts grew.
        assert client.portal.call(delay) == pytest.approx(2)

        def provider_wait():
            queue.runtime.pressure.wait_seconds = lambda: 20
        client.portal.call(provider_wait)
        recover(client, queue, 1)
        assert client.portal.call(delay) == pytest.approx(20, abs=0.5)


def test_recovery_budgets_are_scoped_to_an_action_key(tmp_path):
    counts = {}

    class PerTask:
        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            if payload.get("review_request"):
                return {"role": "assistant", "content": "Noted"}
            if payload["delivery"]["purpose"] == "task.assigned":
                task_id = payload["task"]["id"]
                number = counts.get(task_id, 0)
                counts[task_id] = number + 1
                if task_id == task1 or number % 2 == 0:
                    raise ModelUnavailable("model request timed out")
                return tool("list_artifacts", f"list-{number}", {})
            return {"role": "assistant", "content": "Noted"}

    sandbox = ValidationSandbox()
    model = PerTask()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, others, tokens, goal = context(client)
        owner1, owner2, reviewer = others[:3]
        task1 = register(client, base, lead["member_id"], tokens, goal,
                         terms(owner1["member_id"], reviewer["member_id"]))
        task2 = register(client, base, lead["member_id"], tokens, goal,
                         terms(owner2["member_id"], reviewer["member_id"]))
        queue = scheduler(client)
        run_until_idle(client, queue)
        recover(client, queue, 4)
        assert sorted(counts.values()) == [3, 9]
        assert handoffs(client, queue) == 2
        assert rows(client, queue, "SELECT COUNT(DISTINCT action_key) AS count FROM work_recovery"
                    " WHERE json_extract(action_key, '$[1]')='owner'") == [{"count": 2}]
