"""Git authorization follows the actual task behind an ordinary reply."""

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.git_approvals import GitApprovals
from collaboration_runtime.github_executor import TASK_BRANCH_PREFIX
from test_collaboration import OPERATOR, auth, bootstrap, send
from test_delegation import key, ok, terms
from test_delivery_priority import scheduler
from test_git_approvals import FileSandbox, action, approvals, decision_payload
from test_harness_recovery import build, run_until_idle
from test_task_results import decision, publish, register, review, submission, submit


class LocalExecutor:
    task_branch_repository = "demo"

    def __init__(self):
        self.prepares = []
        self.commits = []
        self.pushes = []
        self.observations = []
        self.observable = True

    def target_identity(self, repository):
        assert repository == "demo"
        return "local-fixture"

    def remote_repository(self, repository, target_identity):
        return None

    def prepare_branch(self, role, repository, ref):
        self.prepares.append((role, repository, ref))
        return "a" * 40

    def create_commit(self, role, repository, ref, files, message):
        self.commits.append((role, repository, ref, files, message))
        return "b" * 40

    def push(self, role, repository, ref, sha):
        self.pushes.append((role, repository, ref, sha))
        return "pending_verification"

    def observe(self, repository, ref, sha):
        self.observations.append((time.monotonic(), repository, ref, sha))
        return "succeeded" if self.observable else "pending_verification"


class Noop:
    async def complete(self, messages, tools):
        return {"role": "assistant", "content": "Noted"}


@pytest.fixture
def work(tmp_path, monkeypatch):
    executor = LocalExecutor()

    async def idle(self):
        await asyncio.Event().wait()

    worker = GitApprovals.run
    monkeypatch.setattr(GitApprovals, "run", idle)
    app = create_app(model=Noop(), sandbox=FileSandbox(), search=object(), state_dir=tmp_path / "state",
                     bootstrap=bootstrap, operator_token=OPERATOR, schedule=False, git_executor=executor)
    with TestClient(app) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        service = queue.runtime.git_approvals
        notification = client.portal.call(lambda: queue.db.execute("""
            SELECT n.message_id FROM delegation_notifications n JOIN collaboration_events e ON n.event_id=e.seq
            WHERE e.type='task.assigned' AND e.object_id=?
        """, (task,)).fetchone()[0])

        def revise(new_owner=owner, new_reviewer=reviewer):
            register(client, base, lead["member_id"], tokens, goal,
                     terms(new_owner["member_id"], new_reviewer["member_id"]), task_id=task, base_revision=1)

        def claim(member, source_notice=notification, sender_token=OPERATOR):
            msg = send(client, base, sender_token, request_id=key(), text="Please make a Git delivery",
                       recipient_id=member["member_id"], reply_to=source_notice)
            # Drain any other formal deliveries without running the intended ordinary reply.
            for _ in range(20):
                job = client.portal.call(queue._claim_one)
                assert job is not None
                checkpoint = client.portal.call(service.runtime.journal.checkpoint, job[1])
                payload = json.loads(checkpoint["history"][0]["content"])
                if payload["message"]["id"] == msg["message_id"]:
                    assert payload["delivery"]["purpose"] == "message" and "task" not in payload
                    return job[1], checkpoint["generation"]

                async def finish():
                    queue.runtime.launch(*job)
                    await queue.runtime.active[job[0]].task

                client.portal.call(finish)
            pytest.fail("ordinary reply was not scheduled")

        def invoke(member, job, name, args):
            return client.portal.call(service.execute, member["session_id"], *job, key(), name, json.dumps(args))

        def commit(member, job):
            return invoke(member, job, "create_git_commit", {"paths": ["demo.txt"], "message": "task changes"})

        def request(member, job, receipt):
            return invoke(member, job, "request_push", {"request_id": key(), "sha": receipt["result"]["sha"]})

        def decide(pending):
            return client.post(f"/v1/approvals/{pending['approval_id']}/decision", headers=auth(OPERATOR),
                               json=decision_payload(pending, "approve", "decision"))

        def process(pending):
            async def execute():
                await service._process(service._action(pending["action_id"]), observe=False)
            client.portal.call(execute)

        yield {"client": client, "base": base, "lead": lead, "goal": goal, "owner": owner, "reviewer": reviewer, "tokens": tokens,
               "task": task, "version": version, "service": service, "executor": executor, "worker": worker,
               "revise": revise, "claim": claim, "invoke": invoke, "commit": commit, "request": request,
               "decide": decide, "process": process}


@pytest.mark.parametrize("scenario", ["reviewer", "revised", "submitted"])
def test_ordinary_task_reply_cannot_create_an_unauthorized_commit(work, scenario):
    actor = work["reviewer"] if scenario == "reviewer" else work["owner"]
    job = work["claim"](actor)
    if scenario == "revised":
        work["revise"]()
    elif scenario == "submitted":
        response = submit(work["client"], f"{work['base']}/tasks/{work['task']}",
                          work["tokens"][actor["member_id"]], submission(work["version"]))
        assert response.is_success, response.text
    prepared = work["invoke"](actor, job, "prepare_git_branch", {})
    assert not prepared["ok"], prepared
    assert work["executor"].prepares == []
    result = work["commit"](actor, job)
    assert not result["ok"], result
    assert work["executor"].commits == []


def test_ordinary_reply_commit_cannot_request_approval_after_revision(work):
    owner = work["owner"]
    job = work["claim"](owner)
    receipt = work["commit"](owner, job)
    assert receipt["ok"], receipt
    assert receipt["result"]["ref"] == TASK_BRANCH_PREFIX + work["task"]
    work["revise"]()
    request = work["request"](owner, job, receipt)
    assert not request["ok"], request
    assert approvals(work["client"], work["base"]) == []


@pytest.mark.parametrize("when", ["decision", "execution"])
@pytest.mark.parametrize("change", ["revision", "submission"])
def test_ordinary_reply_approval_cannot_publish_obsolete_task(work, when, change):
    owner = work["owner"]
    job = work["claim"](owner)
    receipt = work["commit"](owner, job)
    assert receipt["ok"], receipt
    pending = work["request"](owner, job, receipt)
    assert pending["ok"], pending
    pending = pending["result"]

    if when == "execution":
        assert work["decide"](pending).is_success
    if change == "submission":
        response = submit(work["client"], f"{work['base']}/tasks/{work['task']}",
                          work["tokens"][owner["member_id"]], submission(work["version"]))
        assert response.is_success, response.text
    else:
        if when == "execution":
            work["revise"](work["reviewer"], owner)
        else:
            work["revise"]()
    if when == "decision":
        assert work["decide"](pending).status_code == 409
    else:
        work["process"](pending)
    current = action(work["client"], work["base"], work["tokens"][owner["member_id"]], pending["action_id"])
    assert current["status"] == "superseded"
    assert work["executor"].pushes == []


def test_repeated_approval_reports_persisted_supersession(work):
    owner = work["owner"]
    job = work["claim"](owner)
    pending = work["request"](owner, job, work["commit"](owner, job))["result"]
    assert work["decide"](pending).json()["status"] == "approved"
    service = work["service"]

    def supersede():
        with service.db:
            service._supersede(service._action(pending["action_id"]))

    work["client"].portal.call(supersede)
    assert work["decide"](pending).json()["status"] == "superseded"
    assert work["executor"].pushes == []


def test_uncertain_push_is_reconciled_in_running_worker_without_duplicate_wake(work):
    owner = work["owner"]
    client, executor, service = work["client"], work["executor"], work["service"]
    job = work["claim"](owner)
    pending = work["request"](owner, job, work["commit"](owner, job))["result"]
    executor.observable = False
    assert work["decide"](pending).is_success

    async def check():
        task = asyncio.create_task(work["worker"](service))
        try:
            deadline = time.monotonic() + 8
            while len(executor.observations) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert len(executor.observations) >= 2, "worker never retried observation"
            assert executor.observations[1][0] - executor.observations[0][0] >= 0.15
            executor.observable = True
            deadline = time.monotonic() + 8
            while service._action(pending["action_id"])["status"] != "succeeded" and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert service._action(pending["action_id"])["status"] == "succeeded"
            expected = ("demo", TASK_BRANCH_PREFIX + work["task"], pending["sha"])
            assert executor.pushes == [(owner["session_id"], *expected)]
            assert all(observation[1:] == expected for observation in executor.observations)
            assert service.db.execute("SELECT count(*) FROM message_deliveries WHERE purpose='git.result'").fetchone()[0] == 1
            outcomes = service.db.execute("SELECT text FROM team_messages WHERE reply_to=? ORDER BY seq",
                                          (service._action(pending["action_id"])["notice_id"],)).fetchall()
            assert [json.loads(row["text"].removeprefix("Git push outcome: "))["status"] for row in outcomes] == [
                "pending_verification", "succeeded"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    client.portal.call(check)


def test_git_file_collection_waits_for_cancelled_read_cleanup(work, monkeypatch):
    import threading

    from collaboration_runtime.sandbox import SandboxCancelled, sandbox_cancellation

    owner, service = work["owner"], work["service"]
    job = work["claim"](owner)
    entered, cancelling, release, cleaned = (threading.Event() for _ in range(4))

    def read(workspace_id, path):
        cancellation = sandbox_cancellation.get()
        entered.set()
        try:
            if cancellation is not None and cancellation.wait(4):
                cancelling.set()
                assert release.wait(4)
                raise SandboxCancelled("cancelled test read")
            assert release.wait(4)
            return b"file"
        finally:
            cleaned.set()

    monkeypatch.setattr(service.workspace.sandbox, "read_bytes", read)

    async def check():
        call = asyncio.create_task(service.execute(owner["session_id"], *job, key(), "create_git_commit",
                                                  json.dumps({"paths": ["demo.txt"], "message": "cancel"})))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            call.cancel()
            assert await asyncio.to_thread(cancelling.wait, 1), "sandbox read received no cancellation signal"
            assert not call.done(), "Git tool returned before the sandbox read finished cleanup"
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await call
            assert cleaned.is_set()
            assert work["executor"].commits == []
        finally:
            release.set()
            if not call.done():
                call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            assert await asyncio.to_thread(cleaned.wait, 4)

    work["client"].portal.call(check)


def test_worker_services_approved_push_when_observations_remain_due(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from collaboration_runtime import git_approvals
    from test_delegation import context
    from test_scheduler import current_delivery, tool

    class PushEachTask:
        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            if payload["delivery"]["purpose"] != "task.assigned":
                return {"role": "assistant", "content": "Noted"}
            commit = next((m for m in messages if m.get("tool_call_id") == "commit"), None)
            if commit is None:
                return tool("create_git_commit", "commit", {"paths": ["demo.txt"], "message": "task changes"})
            receipt = json.loads(commit["content"])
            assert receipt["ok"], receipt
            return tool("request_push", "push", {"request_id": payload["task"]["id"], "sha": receipt["result"]["sha"]})

    async def idle(self):
        await asyncio.Event().wait()

    worker = GitApprovals.run
    monkeypatch.setattr(GitApprovals, "run", idle)
    monkeypatch.setattr("collaboration_runtime.api.read_llm_config", lambda: {})
    executor = LocalExecutor()
    executor.observable = False
    app = create_app(model=PushEachTask(), sandbox=FileSandbox(), search=object(), state_dir=tmp_path / "state",
                     bootstrap=bootstrap, operator_token=OPERATOR, schedule=False, git_executor=executor)
    with TestClient(app) as client:
        base, lead, others, tokens, goal = context(client)
        for owner in others[:3]:
            register(client, base, lead["member_id"], tokens, goal, terms(owner["member_id"], lead["member_id"]))
        queue = scheduler(client)
        run_until_idle(client, queue)
        first, second, fresh = approvals(client, base)
        for approval in (first, second, fresh):
            response = client.post(f"/v1/approvals/{approval['approval_id']}/decision", headers=auth(OPERATOR),
                                   json=decision_payload(approval, "approve", key()))
            assert response.is_success, response.text
        service = queue.runtime.git_approvals

        async def check():
            for approval in (first, second):
                await service._process(service._action(approval["action_id"]), observe=False)
                assert service._action(approval["action_id"])["status"] == "pending_verification"
            assert len(executor.pushes) == 2
            observation_start = len(executor.observations)
            now = [time.time() + 120]
            monkeypatch.setattr(git_approvals, "time", SimpleNamespace(time=lambda: now[0]))

            def slow_observation(repository, ref, sha):
                # Each observation takes longer than even the maximum backoff,
                # making another old observation due whenever the worker returns.
                now[0] += 61
                executor.observations.append((now[0], repository, ref, sha))
                return "succeeded" if ref == fresh["ref"] else "pending_verification"

            monkeypatch.setattr(executor, "observe", slow_observation)
            task = asyncio.create_task(worker(service))
            try:
                for _ in range(150):
                    await asyncio.sleep(0.02)
                    if len(executor.observations) >= observation_start + 6:
                        break
                assert service._action(fresh["action_id"])["status"] == "succeeded", "due observations starved a new approval"
                assert len(executor.pushes) == 3
                assert {push[2] for push in executor.pushes} == {first["ref"], second["ref"], fresh["ref"]}
                assert {obs[2] for obs in executor.observations[observation_start:]} >= {first["ref"], second["ref"]}
                assert all(service._action(a["action_id"])["status"] in {"pending_verification", "executing"}
                           for a in (first, second))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        client.portal.call(check)


@pytest.mark.parametrize("stage", ["review_pending", "dependency_blocked", "pinned_input_stale", "approved_result"])
def test_recheck_without_current_replacement_decision_cannot_write_git(work, stage):
    client, base, owner, reviewer, tokens = (work[k] for k in ("client", "base", "owner", "reviewer", "tokens"))
    upstream, source = work["task"], work["version"]
    oid, rid = owner["member_id"], reviewer["member_id"]
    upstream_endpoint = f"{base}/tasks/{upstream}"
    original = ok(submit(client, upstream_endpoint, tokens[oid], submission(source)))
    ok(review(client, upstream_endpoint, tokens[rid], original["submission_id"], decision()))
    pinned = [source["version_id"]] if stage == "pinned_input_stale" else []
    downstream = register(client, base, work["lead"]["member_id"], tokens, work["goal"],
                          terms(oid, rid, dependency_ids=[upstream], input_version_ids=pinned))
    endpoint = f"{base}/tasks/{downstream}"
    output = publish(client, base, owner, [work["lead"], reviewer], b"candidate")
    sent = ok(submit(client, endpoint, tokens[oid], submission(output)))
    if stage == "approved_result":
        ok(review(client, endpoint, tokens[rid], sent["submission_id"], decision()))
    work["revise"]()
    if stage in {"dependency_blocked", "pinned_input_stale"}:
        ok(review(client, endpoint, tokens[rid], sent["submission_id"], decision("returned")))
    if stage != "dependency_blocked":
        updated = publish(client, base, owner, [work["lead"], reviewer], b"changed input", source["artifact_id"])
        completed = ok(submit(client, upstream_endpoint, tokens[oid], submission(updated, 2)))
        ok(review(client, upstream_endpoint, tokens[rid], completed["submission_id"], decision(revision=2)))
    assert ok(client.get(endpoint, headers=auth(tokens[oid])))["status"] == "needs_recheck"
    service, executor = work["service"], work["executor"]
    notice = client.portal.call(lambda: service.db.execute("""
        SELECT n.message_id FROM delegation_notifications n JOIN collaboration_events e ON n.event_id=e.seq
        JOIN message_deliveries d ON d.message_id=n.message_id
        WHERE e.type='task.assigned' AND e.object_id=? AND d.session_id=?
    """, (downstream, owner["session_id"])).fetchone()[0])
    job = work["claim"](owner, notice, tokens[work["lead"]["member_id"]])
    for name, args in (("prepare_git_branch", {}),
                       ("create_git_commit", {"paths": ["demo.txt"], "message": "blocked"}),
                       ("request_push", {"request_id": key(), "sha": "b" * 40})):
        receipt = work["invoke"](owner, job, name, args)
        assert not receipt["ok"], receipt
    assert executor.prepares == executor.commits == executor.pushes == []
    assert approvals(client, base) == []
