"""Output grant preflight and submission consistency regressions."""
from functools import partial
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime import api
from test_approved_handoffs import legacy_submission
from test_collaboration import app
from test_delegation import context, ok, terms
from test_task_results import decision, register, review, submit, submission
from test_work_tools import delivery_args, invoke, state, work_result


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch):
    monkeypatch.setattr(api, "read_llm_config", lambda: {})
    monkeypatch.setattr(api.SearchClient, "from_env", lambda: None)


def publish_path(client, base, member, readers, path, content=b"artifact", artifact_id=None):
    return client.portal.call(partial(
        client.app.state.workspace.artifacts.publish,
        team_id=base.rsplit("/", 1)[-1],
        author_session_id=member["session_id"],
        source_path=path,
        content=content,
        artifact_id=artifact_id,
        reader_session_ids=[reader["session_id"] for reader in readers],
    ))


def task_record(client, base, task_id):
    return client.portal.call(client.app.state.delegation._task, base.rsplit("/", 1)[-1], task_id)


def delivery(task, version, **overrides):
    return {**delivery_args(task, version), **overrides}


def readers_of(client, base, version_id):
    return client.portal.call(client.app.state.workspace.artifacts.reference_readers,
                              base.rsplit("/", 1)[-1], version_id)


def assert_grant_guidance(text, path):
    lowered = text.lower()
    assert "output_grants" in text
    assert path in text
    assert "lead" in lowered
    assert "formal" in lowered
    assert "wrong or cannot be published as a file" in lowered
    assert "directory" in lowered or "archive" in lowered


def test_no9_archive_path_mismatch_blocks_all_submission_paths_and_keeps_replay(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, release = others[:3]
        lid, oid, rid, xid = (member["member_id"] for member in (lead, owner, reviewer, release))
        grant = {rid: ["meeting-room-booking"], xid: ["meeting-room-booking"],
                 lid: ["meeting-room-booking"]}
        upstream = register(client, base, lid, tokens, goal,
                            terms(oid, rid, output_grants=grant))
        archive = publish_path(client, base, owner, [reviewer, release, lead],
                               "meeting-room-booking.zip", b"PK\x03\x04archive")
        args = delivery(upstream, archive, evidence=["Archive and smoke checks passed"])

        prepared = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert not prepared["ready"] and prepared["submit_arguments"] is None
        issue = next(issue for issue in prepared["issues"]
                     if issue["code"] == "output_grant_path_missing")
        assert_grant_guidance(issue["message"], "meeting-room-booking")
        assert archive["version_id"] not in json.dumps(prepared["issues"])

        task = task_record(client, base, upstream)
        readiness = client.portal.call(client.app.state.delegation.results.output_grant_readiness,
                                       task, [archive])
        assert readiness["ready"] is False
        missing = next(issue for issue in readiness["issues"]
                       if issue["code"] == "output_grant_path_missing")
        assert_grant_guidance(missing["message"], "meeting-room-booking")
        assert archive["version_id"] not in json.dumps(readiness)

        evidence_submit = invoke(client, owner, "submit_with_evidence", **args)
        assert not evidence_submit["ok"] and evidence_submit["status"] == 409
        assert_grant_guidance(evidence_submit["error"], "meeting-room-booking")
        assert archive["version_id"] not in evidence_submit["error"]

        direct = submit(client, f"{base}/tasks/{upstream}", tokens[oid], submission(archive))
        assert direct.status_code == 409
        assert_grant_guidance(direct.json()["detail"], "meeting-room-booking")
        assert archive["version_id"] not in direct.json()["detail"]

        tool_direct = invoke(client, owner, "submit_result",
                             **{**submission(archive), "task_id": upstream})
        assert not tool_direct["ok"] and tool_direct["status"] == 409
        assert_grant_guidance(tool_direct["error"], "meeting-room-booking")
        assert state(client, base, upstream, owner, tokens)["result"]["submissions"] == []
        assert task_record(client, base, upstream)["terms"]["output_grants"] == grant

        exact = {rid: ["meeting-room-booking.zip"], xid: ["meeting-room-booking.zip"],
                 lid: ["meeting-room-booking.zip"]}
        register(client, base, lid, tokens, goal,
                 terms(oid, rid, output_grants=exact), task_id=upstream, base_revision=1)
        revised_args = delivery(upstream, archive, expected_revision=2,
                                evidence=["Archive and smoke checks passed"])
        assert work_result(invoke(client, owner, "prepare_delivery", **revised_args))["ready"]
        receipt = work_result(invoke(client, owner, "submit_with_evidence", **revised_args))
        ok(review(client, f"{base}/tasks/{upstream}", tokens[rid],
                  receipt["submission_id"], decision(revision=2)))

        register(client, base, lid, tokens, goal,
                 terms(oid, rid, output_grants=grant), task_id=upstream, base_revision=2)
        assert work_result(invoke(client, owner, "submit_with_evidence", **revised_args)) == receipt
        current = delivery(upstream, archive, expected_revision=3,
                           evidence=["Archive and smoke checks passed"])
        blocked = work_result(invoke(client, owner, "prepare_delivery", **current))
        assert not blocked["ready"]
        assert "output_grant_path_missing" in {issue["code"] for issue in blocked["issues"]}


def test_missing_reader_is_actionable_and_never_auto_grants_access(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, release = others[:3]
        lid, oid, rid, xid = (member["member_id"] for member in (lead, owner, reviewer, release))
        grant = {rid: ["meeting-room-booking.zip"], xid: ["meeting-room-booking.zip"],
                 lid: ["meeting-room-booking.zip"]}
        upstream = register(client, base, lid, tokens, goal,
                            terms(oid, rid, output_grants=grant))
        unreadable = publish_path(client, base, owner, [reviewer, lead],
                                  "meeting-room-booking.zip", b"first")
        args = delivery(upstream, unreadable, evidence=["Archive verified"])

        prepared = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert not prepared["ready"]
        issue = next(issue for issue in prepared["issues"]
                     if issue["code"] == "output_grant_reader_missing")
        text = issue["message"]
        assert xid in text and "meeting-room-booking.zip" in text
        assert "publish_artifact" in text and "reader_session_ids" in text
        assert "will not add readers automatically" in text
        assert "Lead" in text and "formal" in text
        assert unreadable["version_id"] not in json.dumps(prepared["issues"])
        assert release["session_id"] not in readers_of(client, base, unreadable["version_id"])

        assert not invoke(client, owner, "submit_with_evidence", **args)["ok"]
        direct = submit(client, f"{base}/tasks/{upstream}", tokens[oid], submission(unreadable))
        assert direct.status_code == 409
        assert "will not add readers automatically" in direct.json()["detail"]
        assert release["session_id"] not in readers_of(client, base, unreadable["version_id"])
        assert state(client, base, upstream, owner, tokens)["result"]["submissions"] == []

        readable = publish_path(client, base, owner, [reviewer, release, lead],
                                "meeting-room-booking.zip", b"second",
                                artifact_id=unreadable["artifact_id"])
        assert release["session_id"] not in readers_of(client, base, unreadable["version_id"])
        assert release["session_id"] in readers_of(client, base, readable["version_id"])
        corrected = delivery(upstream, readable, evidence=["Archive verified"])
        assert work_result(invoke(client, owner, "prepare_delivery", **corrected))["ready"]
        sent = work_result(invoke(client, owner, "submit_with_evidence", **corrected))
        assert sent["submission_id"]


def test_http_submission_replay_survives_grant_revision_and_blocks_new_attempt(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, release = others[:3]
        lid, oid, rid, xid = (member["member_id"] for member in (lead, owner, reviewer, release))
        upstream = register(client, base, lid, tokens, goal,
                            terms(oid, rid, output_grants={xid: ["result.txt"]}))
        item = publish_path(client, base, owner, [reviewer, release, lead], "result.txt")
        body = submission(item)
        first = ok(submit(client, f"{base}/tasks/{upstream}", tokens[oid], body))
        assert ok(submit(client, f"{base}/tasks/{upstream}", tokens[oid], body)) == first

        wrong = {xid: ["meeting-room-booking"]}
        register(client, base, lid, tokens, goal,
                 terms(oid, rid, output_grants=wrong), task_id=upstream, base_revision=1)
        assert ok(submit(client, f"{base}/tasks/{upstream}", tokens[oid], body)) == first
        blocked = submit(client, f"{base}/tasks/{upstream}", tokens[oid],
                         submission(item, 2))
        assert blocked.status_code == 409
        assert_grant_guidance(blocked.json()["detail"], "meeting-room-booking")


def test_extra_private_outputs_and_tasks_without_grants_remain_submittable(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, release = others[:3]
        lid, oid, rid, xid = (member["member_id"] for member in (lead, owner, reviewer, release))

        plain = register(client, base, lid, tokens, goal, terms(oid, rid))
        public = publish_path(client, base, owner, [reviewer], "public.txt", b"public")
        private = publish_path(client, base, owner, [reviewer], "private.txt", b"private")
        plain_args = delivery(plain, public,
                              version_ids=[public["version_id"], private["version_id"]],
                              evidence=["Checked both files"])
        assert work_result(invoke(client, owner, "prepare_delivery", **plain_args))["ready"]
        assert work_result(invoke(client, owner, "submit_with_evidence", **plain_args))["submission_id"]

        shared = register(client, base, lid, tokens, goal,
                          terms(oid, rid, output_grants={xid: ["public.txt"]}))
        granted = publish_path(client, base, owner, [reviewer, release], "public.txt", b"shared")
        companion = publish_path(client, base, owner, [reviewer], "internal.txt", b"internal")
        shared_args = delivery(shared, granted,
                               version_ids=[granted["version_id"], companion["version_id"]],
                               evidence=["Checked shared output"])
        assert work_result(invoke(client, owner, "prepare_delivery", **shared_args))["ready"]
        assert work_result(invoke(client, owner, "submit_with_evidence", **shared_args))["submission_id"]


def test_legacy_submission_remains_reviewable_and_handoff_guidance_is_safe(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, release = others[:3]
        lid, oid, rid, xid = (member["member_id"] for member in (lead, owner, reviewer, release))
        upstream = register(client, base, lid, tokens, goal,
                            terms(oid, rid, output_grants={xid: ["meeting-room-booking"]}))
        archive = publish_path(client, base, owner, [reviewer, release, lead],
                               "meeting-room-booking.zip", b"legacy")
        submission_id = legacy_submission(client, base, upstream, owner, reviewer, submission(archive))
        ok(review(client, f"{base}/tasks/{upstream}", tokens[rid],
                  submission_id, decision()))
        assert state(client, base, upstream, owner, tokens)["status"] == "accepted"

        handoff = work_result(invoke(client, release, "check_task_handoff",
                                     upstream_task_id=upstream))
        assert handoff["state"] == "needs_access"
        guidance = handoff["guidance"]
        assert "exact output_grants file paths" in guidance
        assert "Lead" in guidance and "formal task-revision" in guidance
        assert "directory" in guidance.lower() or "archive" in guidance.lower()
        assert archive["version_id"] not in json.dumps(handoff)
