"""Checked handoffs across author, reviewer, downstream owner and goal Lead."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4
import json

from fastapi.testclient import TestClient

from test_collaboration import app, auth
from test_delegation import context, ok, terms
from test_task_results import publish, register, review, decision, submit, submission


def legacy_submission(client, base, task, owner, reviewer, body):
    """Seed an immutable pre-upgrade submission. Exercise ordinary review and handoff afterward."""
    def insert():
        state = client.app.state
        versions = state.delegation.results._versions(
            base.rsplit("/", 1)[-1], state.auth.member(owner["session_id"]),
            state.auth.member(reviewer["session_id"]), body["version_ids"])
        submission_id = uuid4().hex
        record = {"id": submission_id, "task_id": task, "task_revision": 1,
                  "owner_id": owner["member_id"], "created_at": "legacy", "versions": versions,
                  "evidence": body["evidence"], "open_issues": [], "previous_return_id": None}
        with state.runtime.db as db:
            db.execute("INSERT INTO task_submissions VALUES (?, ?, ?, ?)",
                       (submission_id, task, 1, json.dumps(record)))
        return submission_id
    return client.portal.call(insert)


def test_private_upstream_can_grant_only_a_named_output(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        dev, qa, release = others[:3]
        lid, did, qid, rid = (x["member_id"] for x in (lead, dev, qa, release))
        upstream = register(client, base, lid, tokens, goal, terms(did, qid, output_grants={rid: ["result.txt"]}))
        downstream = register(client, base, lid, tokens, goal, terms(rid, lid, dependency_ids=[upstream]))
        up, down = (f"{base}/tasks/{i}" for i in (upstream, downstream))
        assert client.get(up, headers=auth(tokens[rid])).status_code == 404
        assert ok(client.get(down, headers=auth(tokens[rid])))["status"] == "waiting_dependencies"
        item = publish(client, base, dev, [qa, release], b"shared output")
        sent = ok(submit(client, up, tokens[did], submission(item)))
        ok(review(client, up, tokens[qid], sent["submission_id"], decision()))
        ready = ok(client.get(down, headers=auth(tokens[rid])))
        assert ready["status"] == "ready"
        assert ready["dependency_outputs"][upstream] == [item["version_id"]]
        assert client.get(up, headers=auth(tokens[rid])).status_code == 404
        blocked = register(client, base, lid, tokens, goal, terms(lid, qid, dependency_ids=[upstream]))
        assert ok(client.get(f"{base}/tasks/{blocked}", headers=auth(tokens[lid])))["status"] == "waiting_dependencies"
        register(client, base, lid, tokens, goal, terms(did, qid, output_grants={rid: ["result.txt"]}),
                 task_id=upstream, base_revision=1)
        sent = ok(submit(client, up, tokens[did], submission(item, 2)))
        ok(review(client, up, tokens[qid], sent["submission_id"], decision(revision=2)))
        assert len([d for d in ok(client.get(f"{base}/deliveries", headers=auth(tokens[rid]))) if d["purpose"] == "task.ready"]) == 1


def test_partially_shared_dependency_exposes_only_usable_outputs(tmp_path):
    from functools import partial

    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        dev, qa, release = others[:3]
        lid, did, qid, rid = (x["member_id"] for x in (lead, dev, qa, release))
        up = register(client, base, lid, tokens, goal, terms(did, qid, output_grants={rid: ["result.txt", "private-helper"]}))
        down = register(client, base, lid, tokens, goal, terms(rid, lid, dependency_ids=[up]))
        visible = publish(client, base, dev, [lead, qa, release], b"app")
        hidden = client.portal.call(partial(client.app.state.workspace.artifacts.publish,
            team_id=base.rsplit("/", 1)[-1], author_session_id=dev["session_id"], source_path="private-helper",
            content=b"private", reader_session_ids=[qa["session_id"]]))
        body = submission(visible)
        body["version_ids"].append(hidden["version_id"])
        rejected = submit(client, f"{base}/tasks/{up}", tokens[did], body)
        assert rejected.status_code == 409
        detail = rejected.json()["detail"]
        assert "private-helper" in detail
        assert "Lead" in detail and "formal task-revision" in detail

        legacy_id = legacy_submission(client, base, up, dev, qa, body)
        ok(review(client, f"{base}/tasks/{up}", tokens[qid], legacy_id, decision()))
        view = ok(client.get(f"{base}/tasks/{down}", headers=auth(tokens[rid])))
        assert view["status"] == "waiting_dependencies"
        assert view["dependency_outputs"].get(up) == [visible["version_id"]]
        assert view["dependency_blockers"][up] == "publisher_action_required"
        assert hidden["version_id"] not in str(view) and hidden["artifact_id"] not in str(view)
        assert "private-helper" not in str(view)
        check = client.portal.call(client.app.state.collaboration.execute_tool, lead["session_id"],
                                   "check_task_handoff", json.dumps({"upstream_task_id": up, "member_ids": [rid]}))
        assert check["ok"] and check["result"]["evidence_versions"] == {up: [visible["version_id"]]}
        assert rid in check["result"]["missing_approved_output_member_ids"]
        assert hidden["version_id"] not in str(check) and "private-helper" not in str(check)
        draft = publish(client, base, release, [lead], b"release draft")
        assert submit(client, f"{base}/tasks/{down}", tokens[rid], submission(draft)).status_code == 409
        assert all(d["purpose"] != "task.ready"
                   for d in ok(client.get(f"{base}/deliveries", headers=auth(tokens[rid]))))
        assert client.get(f"{base}/tasks/{up}", headers=auth(tokens[rid])).status_code == 404


def test_waiting_dependency_blocks_formal_submission(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, qa = others[:2]
        lid, oid, qid = (x["member_id"] for x in (lead, owner, qa))
        up = register(client, base, lid, tokens, goal, terms(oid, qid))
        down = register(client, base, lid, tokens, goal, terms(qid, lid, dependency_ids=[up]))
        draft = publish(client, base, qa, [lead], b"preparation")
        request = submission(draft)
        early = submit(client, f"{base}/tasks/{down}", tokens[qid], request)
        assert early.status_code == 409 and "dependenc" in early.text.lower()
        source = publish(client, base, owner, [qa, lead], b"source")
        sent = ok(submit(client, f"{base}/tasks/{up}", tokens[oid], submission(source)))
        start = Barrier(2)
        down_url = f"{base}/tasks/{down}"

        def approve():
            start.wait()
            return ok(review(client, f"{base}/tasks/{up}", tokens[qid], sent["submission_id"], decision()))

        def submit_when_ready():
            start.wait()
            return submit(client, down_url, tokens[qid], request)

        with ThreadPoolExecutor(2) as workers:
            approval_job = workers.submit(approve)
            submission_job = workers.submit(submit_when_ready)
            approval = approval_job.result()
            attempt = submission_job.result()
        if attempt.status_code == 409:
            assert "dependenc" in attempt.text.lower()
            attempt = submit(client, down_url, tokens[qid], request)
        actual = ok(attempt)
        assert actual["event_id"] > approval["event_id"]
        assert ok(submit(client, down_url, tokens[qid], request)) == actual
        db = client.app.state.runtime.db
        basis = client.portal.call(lambda: db.execute(
            "SELECT outputs FROM task_dependency_basis WHERE submission_id=?", (actual["submission_id"],)).fetchone()[0])
        assert json.loads(basis) == {up: [source["version_id"]]}

        # A pre-upgrade submission has its normal immutable record but no captured input basis.
        def simulate_legacy_record():
            with db:
                db.execute("DELETE FROM task_dependency_basis WHERE submission_id=?", (actual["submission_id"],))
        client.portal.call(simulate_legacy_record)
        history = ok(client.get(down_url, headers=auth(tokens[lid])))
        assert history["status"] == "needs_recheck"
        assert history["result"]["submissions"][0]["id"] == actual["submission_id"]
        denied = review(client, down_url, tokens[lid], actual["submission_id"], decision())
        assert denied.status_code == 409 and "basis" in denied.text.lower()
        ok(review(client, down_url, tokens[lid], actual["submission_id"], decision("returned")))
        corrected = publish(client, base, qa, [lead], b"confirmed against approved source", draft["artifact_id"])
        replacement = ok(submit(client, down_url, tokens[qid], submission(corrected)))
        ok(review(client, down_url, tokens[lid], replacement["submission_id"], decision()))


def test_grant_requires_exact_path_and_gives_safe_correction(tmp_path):
    from functools import partial

    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        dev, qa, release = others[:3]
        lid, did, qid, rid = (x["member_id"] for x in (lead, dev, qa, release))
        up = register(client, base, lid, tokens, goal, terms(did, qid, output_grants={rid: ["result.txt"]}))
        down = register(client, base, lid, tokens, goal, terms(rid, lid, dependency_ids=[up]))
        item = client.portal.call(partial(client.app.state.workspace.artifacts.publish,
            team_id=base.rsplit("/", 1)[-1], author_session_id=dev["session_id"],
            source_path="dist/result.txt", content=b"output", reader_session_ids=[qa["session_id"], release["session_id"]]))
        body = submission(item)
        rejected = submit(client, f"{base}/tasks/{up}", tokens[did], body)
        assert rejected.status_code == 409
        detail = rejected.json()["detail"]
        assert "result.txt" in detail
        assert "Lead" in detail and "formal task-revision" in detail
        assert "directory" in detail.lower() or "archive" in detail.lower()

        legacy_id = legacy_submission(client, base, up, dev, qa, body)
        ok(review(client, f"{base}/tasks/{up}", tokens[qid], legacy_id, decision()))
        view = ok(client.get(f"{base}/tasks/{down}", headers=auth(tokens[rid])))
        assert view["dependency_blockers"][up] == "publisher_action_required"
        assert "exact output_grants paths" in view["dependency_guidance"][up]
        assert "dist/result.txt" not in str(view) and item["version_id"] not in str(view)
        register(client, base, lid, tokens, goal, terms(did, qid, output_grants={rid: ["dist/result.txt"]}),
                 task_id=up, base_revision=1)
        sent = ok(submit(client, f"{base}/tasks/{up}", tokens[did], submission(item, 2)))
        ok(review(client, f"{base}/tasks/{up}", tokens[qid], sent["submission_id"], decision(revision=2)))
        ready = ok(client.get(f"{base}/tasks/{down}", headers=auth(tokens[rid])))
        assert ready["status"] == "ready" and ready["dependency_outputs"][up] == [item["version_id"]]
