"""Response capacity stays available while other model requests are in flight."""
import asyncio
import json
import threading
import time

from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.model import ModelUnavailable
from collaboration_runtime.scheduler import DeliveryScheduler
from test_clarifications import ask
from test_collaboration import OPERATOR, auth, bootstrap, send, setup_team
from test_delegation import action, context, create, key, ok, terms
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import register


def service(path, model, *, git_executor=None):
    return create_app(
        model=model,
        sandbox=FileSandbox(),
        search=object(),
        bootstrap=bootstrap,
        operator_token=OPERATOR,
        state_dir=path,
        schedule=False,
        git_targets_dir=path / "targets" if git_executor is not None else None,
        git_executor=git_executor,
    )


def wait_for(predicate, *, timeout=3.0, message="condition", worker=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if worker is not None and worker.done():
            worker.result()
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError(f"Timed out waiting for {message}")


def rows(client, query, params=()):
    def read():
        return [dict(row) for row in client.app.state.runtime.db.execute(query, params)]

    return client.portal.call(read)


def update(client, query, params=()):
    def write():
        db = client.app.state.runtime.db
        with db:
            return db.execute(query, params).rowcount

    return client.portal.call(write)


def mark_goal_assignment_consumed(client, goal_id):
    update(
        client,
        """
        UPDATE message_deliveries SET status = 'completed'
        WHERE message_id = (SELECT source_message_id FROM team_goals WHERE id = ?)
          AND purpose = 'message'
        """,
        (goal_id,),
    )


def run_claim(client, queue):
    async def run():
        job = queue._claim_one()
        assert job is not None
        queue.runtime.launch(*job)
        await queue.runtime.active[job[0]].task

    client.portal.call(run)


def force_due(client, queue):
    update(
        client,
        "UPDATE work_recovery SET next_at = 0 WHERE state = 'retrying'",
    )
    client.portal.call(setattr, queue.runtime.recovery, "next_sweep", 0)


def stop_scheduler(runtime, worker, model):
    runtime.closing = True
    model.release_all()
    worker.result(timeout=6)


class HeldModel:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()
        self.released = False
        self.active = 0
        self.max_active = 0

    def record(self, payload):
        delivery = payload["delivery"]
        call = {
            "session": delivery["session_id"],
            "purpose": delivery["purpose"],
            "message_id": delivery["message_id"],
            "text": payload["message"]["text"],
            "work_purpose": payload.get("work_purpose"),
            "answers": len(payload.get("answers", ())),
        }
        gate = threading.Event()
        with self.lock:
            if self.released:
                gate.set()
            self.calls.append((call, gate))
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        return gate

    @staticmethod
    def payload(messages):
        try:
            return current_delivery(messages)
        except AssertionError:
            for message in reversed(messages):
                if message.get("role") != "user":
                    continue
                try:
                    value = json.loads(message.get("content", ""))
                except (TypeError, ValueError):
                    continue
                if isinstance(value, dict) and str(value.get("type", "")).startswith("fork."):
                    return {
                        "delivery": {
                            "session_id": "assistant",
                            "purpose": "assistant",
                            "message_id": "assistant",
                        },
                        "message": {"text": value.get("purpose", "")},
                    }
            raise

    def finish(self):
        with self.lock:
            self.active -= 1

    @staticmethod
    def wait(gate):
        return gate.wait(8)

    async def complete(self, messages, tools):
        payload = self.payload(messages)
        gate = self.record(payload)
        try:
            if not await asyncio.to_thread(self.wait, gate):
                raise AssertionError("test did not release held model request")
            return {"role": "assistant", "content": "held request completed"}
        finally:
            self.finish()

    def release_all(self):
        with self.lock:
            self.released = True
            gates = [gate for _, gate in self.calls]
        for gate in gates:
            gate.set()

    def release_matching(self, predicate):
        with self.lock:
            gates = [gate for call, gate in self.calls if predicate(call)]
        for gate in gates:
            gate.set()

    def matching(self, *, purpose=None, session=None):
        with self.lock:
            return [
                dict(call)
                for call, _ in self.calls
                if (purpose is None or call["purpose"] == purpose)
                and (session is None or call["session"] == session)
            ]


class QuickModel:
    async def complete(self, messages, tools):
        return {"role": "assistant", "content": "anchor completed"}


class TimeoutOwner:
    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        if payload["delivery"]["purpose"] == "task.assigned":
            raise ModelUnavailable("model decision timed out")
        return {"role": "assistant", "content": "Noted"}


class GitSetupModel:
    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        assert payload["delivery"]["purpose"] == "message"
        tool_messages = [message for message in messages if message.get("role") == "tool"]
        commit = next((message for message in tool_messages if message.get("tool_call_id") == "commit"), None)
        push = next((message for message in tool_messages if message.get("tool_call_id") == "push"), None)
        if commit is None:
            return tool("create_git_commit", "commit", {
                "repository": "demo",
                "ref": "refs/heads/main",
                "paths": ["demo.txt"],
                "message": "approval result scheduling",
            })
        sha = __import__("json").loads(commit["content"])["result"]["sha"]
        if push is None:
            return tool("request_push", "push", {
                "request_id": "push-approval",
                "repository": "demo",
                "ref": "refs/heads/main",
                "sha": sha,
            })
        return {"role": "assistant", "content": "Waiting for approval"}


class FileSandbox(Sandbox):
    def read_bytes(self, workspace_id, path):
        assert path == "demo.txt"
        return b"approval result fixture\n"


class FakeGitExecutor:
    task_branch_repository = None

    def target_identity(self, repository):
        return f"fixture:{repository}"

    def remote_repository(self, repository, target_identity):
        return None

    def create_commit(self, session_id, repository, ref, files, message):
        return "a" * 40

    def push(self, session_id, repository, ref, sha):
        return "succeeded"

    def observe(self, repository, ref, sha):
        return "succeeded"


def test_direct_user_message_runs_during_long_normal_inference(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        owner1, owner2, target = others
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner1["member_id"], lead["member_id"]))
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner2["member_id"], lead["member_id"]))
        state = client.app.state
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=2)
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(lambda: model.matching(purpose="task.assigned"), message="a long task",
                     worker=worker)
            time.sleep(0.35)
            assert len(model.matching(purpose="task.assigned")) == 1
            assert len(state.runtime.active) == 1
            send(client, base, OPERATOR, request_id=key(), text="answer now",
                 recipient_id=target["member_id"])
            wait_for(lambda: model.matching(purpose="message", session=target["session_id"]),
                     timeout=2.5, message="direct user message", worker=worker)
            assert len(model.matching(purpose="task.assigned")) == 1
            assert len(state.runtime.active) == 2
            assert model.max_active == 2
            first, = model.matching(purpose="task.assigned")
            model.release_matching(
                lambda call: call["purpose"] == "task.assigned"
                and call["session"] == first["session"]
            )
            wait_for(lambda: len(model.matching(purpose="task.assigned")) == 2,
                     timeout=2.5, message="next normal task", worker=worker)
            assert len(state.runtime.active) == 2
            assert len(model.matching(purpose="message", session=target["session_id"])) == 1
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_clarification_answer_runs_during_long_normal_inference(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        asker, owner1, owner2 = others
        register(client, base, lead["member_id"], tokens, goal,
                 terms(asker["member_id"], lead["member_id"]))
        notice, = rows(client, """
            SELECT message_id FROM message_deliveries
            WHERE session_id = ? AND purpose = 'task.assigned' AND status = 'pending'
        """, (asker["session_id"],))
        question = ask(client, asker, key(), notice["message_id"], "Which delivery format?")
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner1["member_id"], lead["member_id"]))
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner2["member_id"], lead["member_id"]))
        state = client.app.state
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=2)
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(lambda: model.matching(purpose="task.assigned"), message="a long task",
                     worker=worker)
            time.sleep(0.35)
            send(client, base, OPERATOR, request_id=key(), text="Use CSV",
                 reply_to=question["question"]["question_id"])
            wait_for(
                lambda: model.matching(purpose="clarification.resume", session=asker["session_id"]),
                timeout=2.5, message="clarification resume", worker=worker,
            )
            resumed, = model.matching(purpose="clarification.resume")
            assert resumed["answers"] == 1
            assert len(model.matching(purpose="task.assigned")) == 1
            assert len(state.runtime.active) == 2
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_reserved_slot_preserves_normal_throughput(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        reviewer = lead["member_id"]
        for owner in (lead, *others):
            task_reviewer = others[0]["member_id"] if owner is lead else reviewer
            register(client, base, lead["member_id"], tokens, goal,
                     terms(owner["member_id"], task_reviewer))
        state = client.app.state
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=4)
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(lambda: len(model.matching(purpose="task.assigned")) == 3,
                     message="three normal slots", worker=worker)
            time.sleep(0.3)
            assert len(model.matching(purpose="task.assigned")) == 3
            assert len(state.runtime.active) == 3
            first = model.matching(purpose="task.assigned")[0]
            model.release_matching(
                lambda call: call["purpose"] == "task.assigned"
                and call["session"] == first["session"]
            )
            wait_for(lambda: len(model.matching(purpose="task.assigned")) == 4,
                     timeout=2.5, message="queued normal task", worker=worker)
            assert len(state.runtime.active) == 3
            assert model.max_active <= 3
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_response_deliveries_run_in_parallel_and_leave_a_normal_slot(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        for member in others:
            send(client, base, OPERATOR, request_id=key(), text=f"Reply to {member['member_id']}",
                 recipient_id=member["member_id"])
        extra = send(client, base, OPERATOR, request_id=key(), text="Reply to lead",
                     recipient_id=lead["member_id"])
        state = client.app.state
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=4)
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(lambda: len(model.matching(purpose="message")) == 3,
                     timeout=2.5, message="three concurrent user responses", worker=worker)
            time.sleep(0.25)
            assert len(model.matching(purpose="message")) == 3
            assert model.matching(session=lead["session_id"]) == []
            assert {call["session"] for call in model.matching(purpose="message")} == {
                member["session_id"] for member in others
            }
            assert len(state.runtime.active) == 3
            assert model.max_active == 3

            update(
                client,
                "UPDATE message_deliveries SET status = 'completed' "
                "WHERE message_id = ? AND session_id = ? AND purpose = 'message' AND status = 'pending'",
                (extra["message_id"], lead["session_id"]),
            )
            # Confirm as proposer last. Otherwise the scheduler can pick up a
            # proposal notification and HeldModel will keep the fourth slot busy.
            proposer, reviewer = lead["member_id"], others[0]["member_id"]
            proposal = create(client, base, tokens[proposer], goal,
                              terms(proposer, reviewer))["proposal_id"]
            for member in (reviewer, proposer):
                ok(action(client, proposal, tokens[member], "confirm"))
            ok(action(client, proposal, tokens[proposer], "assign"))
            wait_for(
                lambda: model.matching(purpose="task.assigned", session=lead["session_id"]),
                timeout=2.5, message="normal work in the reserved slot", worker=worker,
            )
            assert len(state.runtime.active) == 4
            assert model.max_active == 4
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_goal_plan_does_not_take_a_response_slot(tmp_path):
    from test_delivery_plan import bind, software_plan
    from test_work_tools import invoke, work_result

    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        request = software_plan(goal, lead, others)
        request["items"] = request["items"][:1]
        work_result(invoke(client, lead, "plan_delivery", **request))
        bind(client, base, lead, tokens, goal, 0)
        update(client, "UPDATE message_deliveries SET status = 'completed' WHERE status = 'pending'")
        state = client.app.state
        state.runtime.recovery.next_sweep = 0
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=2)
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(
                lambda: model.matching(purpose="goal.plan", session=lead["session_id"]),
                timeout=2.5, message="lead planning", worker=worker,
            )
            target = others[1]
            send(client, base, OPERATOR, request_id=key(), text="Answer now",
                 recipient_id=target["member_id"])
            wait_for(
                lambda: model.matching(purpose="message", session=target["session_id"]),
                timeout=2.5, message="user response beside long planning", worker=worker,
            )
            assert len(state.runtime.active) == 2
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_user_assignment_does_not_take_a_response_slot(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        send(client, base, OPERATOR, request_id=key(), text="A long task registration", kind="assignment")
        state = client.app.state
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=2)
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(
                lambda: model.matching(purpose="message", session=lead["session_id"]),
                timeout=2.5, message="user assignment work", worker=worker,
            )
            target = others[0]
            send(client, base, OPERATOR, request_id=key(), text="Answer now",
                 recipient_id=target["member_id"])
            wait_for(
                lambda: model.matching(purpose="message", session=target["session_id"]),
                timeout=2.5, message="user response beside assignment work", worker=worker,
            )
            assert len(state.runtime.active) == 2
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_delegation_proposal_does_not_take_a_response_slot(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        owner, target = others[:2]
        create(client, base, tokens[lead["member_id"]], goal,
               terms(owner["member_id"], lead["member_id"]))
        state = client.app.state
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=2)
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(
                lambda: model.matching(purpose="delegation.proposal", session=owner["session_id"]),
                timeout=2.5, message="proposal work", worker=worker,
            )
            send(client, base, OPERATOR, request_id=key(), text="Answer now",
                 recipient_id=target["member_id"])
            wait_for(
                lambda: model.matching(purpose="message", session=target["session_id"]),
                timeout=2.5, message="user response beside proposal work", worker=worker,
            )
            assert len(state.runtime.active) == 2
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_lead_replan_runs_during_long_normal_inference(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        failed_owner, owner1, owner2 = others
        register(client, base, lead["member_id"], tokens, goal,
                 terms(failed_owner["member_id"], owner1["member_id"]))
        state = client.app.state
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=2)
        state.runtime.model = TimeoutOwner()
        for attempt in range(3):
            if attempt:
                force_due(client, queue)
            run_claim(client, queue)
        replan, = rows(client, """
            SELECT event_id, session_id FROM message_deliveries
            WHERE purpose = 'task.replan' AND status = 'pending'
        """)
        assert replan["session_id"] == lead["session_id"]
        update(client, """
            UPDATE message_deliveries SET status = 'blocked'
            WHERE event_id = ? AND session_id = ? AND purpose = 'task.replan'
        """, (replan["event_id"], replan["session_id"]))
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner1["member_id"], failed_owner["member_id"]))
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner2["member_id"], failed_owner["member_id"]))
        state.runtime.model = model
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(lambda: model.matching(purpose="task.assigned"), message="a long task",
                     worker=worker)
            time.sleep(0.35)
            update(client, """
                UPDATE message_deliveries SET status = 'pending'
                WHERE event_id = ? AND session_id = ? AND purpose = 'task.replan'
            """, (replan["event_id"], replan["session_id"]))
            wait_for(
                lambda: model.matching(purpose="task.replan", session=lead["session_id"]),
                timeout=2.5, message="Lead replan", worker=worker,
            )
            assert len(model.matching(purpose="task.assigned")) == 1
            assert len(state.runtime.active) == 2
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_git_authorization_result_runs_during_long_normal_inference(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model, git_executor=FakeGitExecutor())) as client:
        base, lead, others, tokens = setup_team(client)
        source = send(client, base, OPERATOR, request_id=key(), text="Shared goal", kind="assignment")
        goal = ok(client.post(
            f"{base}/goals", headers=auth(tokens[lead["member_id"]]),
            json={"request_id": key(), "source_message_id": source["message_id"]},
        ))["goal_id"]
        mark_goal_assignment_consumed(client, goal)
        send(client, base, OPERATOR, request_id=key(), text="Commit and request push")
        state = client.app.state
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=2)
        state.runtime.model = GitSetupModel()
        run_claim(client, queue)
        approval, = ok(client.get(f"{base}/approvals", headers=auth(OPERATOR)))
        owner1, owner2, reviewer = others
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner1["member_id"], reviewer["member_id"]))
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner2["member_id"], reviewer["member_id"]))
        state.runtime.model = model
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=4)
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(lambda: model.matching(purpose="task.assigned"), message="a long task",
                     worker=worker)
            time.sleep(0.35)
            send(client, base, OPERATOR, request_id=key(), text="Slow private chat",
                 recipient_id=reviewer["member_id"])
            wait_for(
                lambda: model.matching(purpose="message", session=reviewer["session_id"]),
                timeout=2.5, message="slow private chat", worker=worker,
            )
            payload = {
                "request_id": key(),
                "decision": "approve",
                **{field: approval[field] for field in ("action", "repository", "ref", "sha", "digest")},
            }
            response = client.post(
                f"/v1/approvals/{approval['approval_id']}/decision",
                headers=auth(OPERATOR), json=payload,
            )
            assert response.is_success, response.text
            wait_for(
                lambda: model.matching(purpose="git.result", session=lead["session_id"]),
                timeout=3, message="Git authorization result", worker=worker,
            )
            assert len(model.matching(purpose="task.assigned")) == 2
            assert len(state.runtime.active) == 4
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_degraded_capacity_keeps_one_response_slot_and_respects_limit(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        owner1, owner2, target = others
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner1["member_id"], lead["member_id"]))
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner2["member_id"], lead["member_id"]))
        send(client, base, OPERATOR, request_id=key(), text="urgent reply",
             recipient_id=target["member_id"])
        state = client.app.state
        pressure = state.runtime.pressure
        pressure.resume_at = time.monotonic() + 30
        pressure.reduced_until = 0
        pressure.divisor = 1
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=4)
        worker = client.portal.start_task_soon(queue.run)
        try:
            time.sleep(0.3)
            assert model.calls == []
            pressure.resume_at = 0
            pressure.divisor = 2
            pressure.reduced_until = time.monotonic() + 60
            wait_for(lambda: model.matching(purpose="message", session=target["session_id"]),
                     timeout=2.5, message="degraded response slot", worker=worker)
            wait_for(lambda: model.matching(purpose="task.assigned"), message="normal task",
                     worker=worker)
            assert len(model.matching(purpose="task.assigned")) == 1
            assert len(state.runtime.active) == 2
            pressure.divisor = 1
            pressure.reduced_until = 0
            wait_for(lambda: len(model.matching(purpose="task.assigned")) == 2,
                     timeout=2.5, message="restored normal capacity", worker=worker)
            assert len(state.runtime.active) == 3
            assert model.max_active <= 4
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_single_capacity_releases_slot_for_next_turn(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        owner1, owner2 = others[:2]
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner1["member_id"], lead["member_id"]))
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner2["member_id"], lead["member_id"]))
        state = client.app.state
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=1)
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(lambda: model.matching(purpose="task.assigned"), message="first single-slot turn",
                     worker=worker)
            time.sleep(0.25)
            assert len(model.matching(purpose="task.assigned")) == 1
            assert len(state.runtime.active) == 1
            model.release_all()
            wait_for(lambda: len(model.matching(purpose="task.assigned")) >= 2,
                     message="next single-slot turn", worker=worker)
            assert {call["session"] for call in model.matching(purpose="task.assigned")} == {
                owner1["session_id"], owner2["session_id"],
            }
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}


def test_closing_stops_new_dispatch_and_releases_active_turns(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        owner, target = others[:2]
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner["member_id"], lead["member_id"]))
        send(client, base, OPERATOR, request_id=key(), text="must not start after close",
             recipient_id=target["member_id"])
        state = client.app.state
        queue = DeliveryScheduler(state.runtime, state.collaboration, state.workspace, max_parallel=1)
        worker = client.portal.start_task_soon(queue.run)
        wait_for(lambda: model.matching(purpose="task.assigned"), message="active turn before close",
                 worker=worker)
        state.runtime.closing = True
        time.sleep(0.25)
        assert not model.matching(purpose="message", session=target["session_id"])
        model.release_all()
        worker.result(timeout=6)
    assert state.runtime.active == {}


def test_assistant_jobs_do_not_take_the_response_slot(tmp_path):
    model = HeldModel()
    with TestClient(service(tmp_path, model)) as client:
        base, lead, others, tokens, goal = context(client)
        mark_goal_assignment_consumed(client, goal)
        state = client.app.state
        state.runtime.model = QuickModel()
        response = client.post(
            f"/v1/sessions/{lead['session_id']}/turns",
            headers=auth(tokens[lead["member_id"]]),
            json={"text": "completed anchor"},
        )
        assert response.status_code == 202, response.text
        anchor = response.json()["turn_id"]
        wait_for(
            lambda: not state.runtime.active and rows(
                client, "SELECT status FROM turns WHERE id = ?", (anchor,),
            )[0]["status"] == "completed",
            message="anchor turn",
        )
        fork = ok(client.post(
            f"/v1/sessions/{lead['session_id']}/forks",
            headers=auth(tokens[lead["member_id"]]),
            json={
                "request_id": key(),
                "from_turn_id": anchor,
                "goal_id": goal,
                "scope_id": key(),
                "purpose": "bounded assistant work",
            },
        ))
        assert fork["status"] == "active"
        owner1, owner2, target = others
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner1["member_id"], lead["member_id"]))
        register(client, base, lead["member_id"], tokens, goal,
                 terms(owner2["member_id"], lead["member_id"]))
        state.runtime.model = model
        queue = DeliveryScheduler(
            state.runtime, state.collaboration, state.workspace, max_parallel=2,
        )
        worker = client.portal.start_task_soon(queue.run)
        try:
            wait_for(lambda: model.matching(purpose="task.assigned"),
                     message="first normal task", worker=worker)
            time.sleep(0.35)
            assert model.matching(purpose="assistant") == []
            assert len(model.matching(purpose="task.assigned")) == 1
            assert len(state.runtime.active) == 1
            send(client, base, OPERATOR, request_id=key(), text="priority reply",
                 recipient_id=target["member_id"])
            wait_for(
                lambda: model.matching(purpose="message", session=target["session_id"]),
                timeout=2.5, message="user reply beside ordinary work", worker=worker,
            )
            assert model.matching(purpose="assistant") == []
            assert len(model.matching(purpose="task.assigned")) == 1
            assert len(state.runtime.active) == 2
        finally:
            stop_scheduler(state.runtime, worker, model)
    assert state.runtime.active == {}
