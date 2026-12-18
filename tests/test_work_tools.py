"""Formal-member work context and evidence-backed delivery tools."""
from functools import partial
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime import api
from test_collaboration import app, auth
from test_delegation import context, key, ok, terms
from test_task_results import decision, publish, register, review, submission, submit


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch):
    monkeypatch.setattr(api, "read_llm_config", lambda: {})
    monkeypatch.setattr(api.SearchClient, "from_env", lambda: None)


def invoke(client, member, name, **arguments):
    return client.portal.call(client.app.state.collaboration.execute_tool,
                              member["session_id"], name, json.dumps(arguments))


def work_result(response):
    assert response["ok"], response
    return response["result"]


def delivery_args(task, version, **extra):
    return dict(task_id=task, expected_revision=1, version_ids=[version["version_id"]],
                evidence=["Local check passed"], **extra)


def state(client, base, task, member, tokens):
    return ok(client.get(f"{base}/tasks/{task}", headers=auth(tokens[member["member_id"]])))


def test_current_work_scopes_tasks_and_private_dependency(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, downstream = others[:3]
        lid, oid, rid, did = (m["member_id"] for m in (lead, owner, reviewer, downstream))
        upstream = register(client, base, lid, tokens, goal,
                            terms(oid, rid, deliverables=["PRIVATE UPSTREAM DETAIL"],
                                  output_grants={did: ["result.txt"]}))
        task = register(client, base, lid, tokens, goal,
                        terms(did, lid, dependency_ids=[upstream]))
        published = publish(client, base, owner, [reviewer, downstream, lead], b"visible output")
        hidden = client.portal.call(partial(client.app.state.workspace.artifacts.publish,
            team_id=base.rsplit("/", 1)[-1], author_session_id=owner["session_id"],
            source_path="hidden-secret.txt", content=b"hidden body",
            reader_session_ids=[reviewer["session_id"]]))
        body = submission(published)
        body["version_ids"].append(hidden["version_id"])
        sent = ok(submit(client, f"{base}/tasks/{upstream}", tokens[oid], body))
        ok(review(client, f"{base}/tasks/{upstream}", tokens[rid], sent["submission_id"], decision()))

        view = work_result(invoke(client, downstream, "get_current_work", goal_id=goal))
        assert [item["task_id"] for item in view["tasks"]] == [task]
        item = view["tasks"][0]
        assert item["revision"] == 1 and item["role"] == "owner" and item["status"] == "ready"
        assert item["dependency_outputs"] == {upstream: [published["version_id"]]}
        assert item["dependency_blockers"] == {}
        assert item["inputs"][0]["version_id"] == published["version_id"]
        assert "prepare_delivery" in item["next_actions"]
        assert all(secret not in json.dumps(view) for secret in (
            "PRIVATE UPSTREAM DETAIL", hidden["version_id"], "hidden-secret.txt", "visible output"))
        denied = invoke(client, downstream, "get_current_work", task_id=upstream)
        absent = invoke(client, downstream, "get_current_work", task_id=key())
        assert denied == absent and denied["status"] == 404
        assert "check_task_handoff" in denied["next_action"]
        assert "omit member_ids" in denied["next_action"]
        handoff = work_result(invoke(client, downstream, "check_task_handoff", upstream_task_id=upstream))
        assert handoff["evidence_versions"] == {upstream: [published["version_id"]]}


def test_prepare_exact_delivery_is_read_only_and_submit_replays(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = (m["member_id"] for m in (lead, owner, reviewer))
        source_task = register(client, base, lid, tokens, goal, terms(lid, rid, output_grants={oid: ["result.txt"]}))
        dependency = publish(client, base, lead, [owner, reviewer], b"approved input")
        sent = ok(submit(client, f"{base}/tasks/{source_task}", tokens[lid], submission(dependency)))
        ok(review(client, f"{base}/tasks/{source_task}", tokens[rid], sent["submission_id"], decision()))
        task = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[source_task]))
        output = publish(client, base, owner, [reviewer], b"exact output")
        newer = publish(client, base, owner, [reviewer], b"newer edition", output["artifact_id"])
        args = delivery_args(task, output, evidence_versions={source_task: [dependency["version_id"]]})
        before = state(client, base, task, owner, tokens)
        prepared = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert prepared["ready"] and prepared["issues"] == []
        assert prepared["submit_arguments"]["version_ids"] == [output["version_id"]]
        assert prepared["submit_arguments"]["evidence_versions"] == args["evidence_versions"]
        assert newer["version_id"] not in str(prepared)
        assert state(client, base, task, owner, tokens) == before

        first = work_result(invoke(client, owner, "submit_with_evidence", **prepared["submit_arguments"]))
        second = work_result(invoke(client, owner, "submit_with_evidence", **args))
        assert first == second
        current = state(client, base, task, owner, tokens)
        assert current["status"] == "pending_review"
        assert len(current["result"]["submissions"]) == 1
        stored = current["result"]["submissions"][0]
        assert stored["id"] == first["submission_id"]
        assert [v["version_id"] for v in stored["versions"]] == [output["version_id"]]
        assert stored["evidence_versions"] == args["evidence_versions"]
        reviewer_view = work_result(invoke(client, reviewer, "get_current_work", task_id=task))["tasks"][0]
        assert reviewer_view["role"] == "reviewer" and reviewer_view["status"] == "pending_review"
        assert reviewer_view["submission_id"] == first["submission_id"]
        assert reviewer_view["review_packet"]["versions"][0]["version_id"] == output["version_id"]
        assert "review_result" in reviewer_view["next_actions"]
        assert state(client, base, task, owner, tokens)["status"] == "pending_review"
        ok(review(client, f"{base}/tasks/{task}", tokens[rid], first["submission_id"], decision()))
        assert work_result(invoke(client, owner, "submit_with_evidence", **args)) == first
        assert state(client, base, task, owner, tokens)["status"] == "accepted"


def test_preflight_blocks_invalid_revision_integrity_permissions_and_missing_evidence(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, outsider = others[:3]
        task = register(client, base, lead["member_id"], tokens, goal,
                        terms(owner["member_id"], reviewer["member_id"]))
        valid = publish(client, base, owner, [reviewer], b"valid")
        private = publish(client, base, owner, [], b"not readable by reviewer")
        unrelated = publish(client, base, outsider, [], b"private outsider")
        args = delivery_args(task, valid)
        for changed, code in [
            ({"expected_revision": 2}, "revision_changed"),
            ({"evidence": []}, "missing_evidence"),
            ({"version_ids": [private["version_id"]]}, "reviewer_access_required"),
            ({"version_ids": [unrelated["version_id"]]}, "result_version_unavailable"),
            ({"verification_receipt_ids": [key()]}, "verification_receipt_unavailable"),
        ]:
            supplied = {**args, **changed}
            preflight = work_result(invoke(client, owner, "prepare_delivery", **supplied))
            assert not preflight["ready"] and code in {i["code"] for i in preflight["issues"]}
            assert not invoke(client, owner, "submit_with_evidence", **supplied)["ok"]
        hidden = work_result(invoke(client, owner, "prepare_delivery", **args,
                                    evidence_versions={key(): [key()]}))
        assert not hidden["ready"] and "evidence_source_unavailable" in {i["code"] for i in hidden["issues"]}
        actual = tmp_path / "team-artifacts" / valid["version_id"] / "artifact"
        actual.write_bytes(b"corrupt")
        prepared = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert not prepared["ready"]
        assert "result_integrity_failed" in {i["code"] for i in prepared["issues"]}
        assert not invoke(client, owner, "submit_with_evidence", **args)["ok"]
        assert not invoke(client, reviewer, "prepare_delivery", **args)["ok"]
        assert not invoke(client, reviewer, "submit_with_evidence", **args)["ok"]
        assert state(client, base, task, owner, tokens)["result"]["submissions"] == []


def test_waiting_dependency_and_assistant_cannot_submit(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = (m["member_id"] for m in (lead, owner, reviewer))
        source = register(client, base, lid, tokens, goal, terms(lid, rid, output_grants={oid: ["result.txt"]}))
        task = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[source]))
        output = publish(client, base, owner, [reviewer], b"draft")
        args = delivery_args(task, output)
        tasks = work_result(invoke(client, owner, "get_current_work", task_id=task))["tasks"]
        assert len(tasks) == 1
        context_view = tasks[0]
        assert context_view["dependency_blockers"][source] == "awaiting_approval"
        assert "submit_with_evidence" not in context_view["next_actions"]
        prepared = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert not prepared["ready"] and "dependencies_not_ready" in {i["code"] for i in prepared["issues"]}
        assert not invoke(client, owner, "submit_with_evidence", **args)["ok"]

        helper = key()
        workspace = client.app.state.workspace
        client.portal.call(partial(workspace.register_assistant, parent_session_id=owner["session_id"],
                                   session_id=helper, scope_id=key(), prompt="Draft",
                                   version_ids=[], allowed_tools=["create_proposal"]))
        collaboration = client.app.state.collaboration
        names = {t["function"]["name"] for t in client.portal.call(collaboration.delegation_tools.tools_for, helper)}
        assert "create_proposal" in names
        assert not names.intersection({"get_current_work", "prepare_delivery", "submit_with_evidence"})
        for name, body in (("get_current_work", {}), ("prepare_delivery", args), ("submit_with_evidence", args)):
            denied = invoke(client, {"session_id": helper}, name, **body)
            assert not denied["ok"] and denied["status"] == 403
        assert state(client, base, task, owner, tokens)["result"]["submissions"] == []



def test_direct_submission_reuses_request_across_version_order(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        task = register(client, base, lead["member_id"], tokens, goal,
                        terms(owner["member_id"], reviewer["member_id"]))
        first = publish(client, base, owner, [reviewer], b"first document")
        second = client.portal.call(partial(client.app.state.workspace.artifacts.publish,
            team_id=base.rsplit("/", 1)[-1], author_session_id=owner["session_id"],
            source_path="report.txt", content=b"report", reader_session_ids=[reviewer["session_id"]]))
        args = delivery_args(task, first)
        args["version_ids"].append(second["version_id"])
        receipt = work_result(invoke(client, owner, "submit_with_evidence", **args))
        replay = work_result(invoke(client, owner, "submit_with_evidence",
                                    **{**args, "version_ids": list(reversed(args["version_ids"]))}))
        assert replay == receipt
        changed = invoke(client, owner, "submit_with_evidence", **{**args, "evidence": ["Different claim"]})
        assert not changed["ok"] and changed["status"] == 409
        assert len(state(client, base, task, owner, tokens)["result"]["submissions"]) == 1

    with TestClient(app(tmp_path)) as client:
        assert work_result(invoke(client, owner, "submit_with_evidence", **args)) == receipt
        assert len(state(client, base, task, owner, tokens)["result"]["submissions"]) == 1


def test_evidence_source_visibility_and_optional_dependency_evidence(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, other = others[:3]
        lid, oid, rid, xid = (m["member_id"] for m in (lead, owner, reviewer, other))
        hidden_task = register(client, base, lid, tokens, goal, terms(xid, lid))
        hidden_output = publish(client, base, other, [lead], b"secret")
        sent = ok(submit(client, f"{base}/tasks/{hidden_task}", tokens[xid], submission(hidden_output)))
        ok(review(client, f"{base}/tasks/{hidden_task}", tokens[lid], sent["submission_id"], decision()))
        upstream = register(client, base, lid, tokens, goal,
                            terms(lid, rid, output_grants={oid: ["result.txt"]}))
        source_output = publish(client, base, lead, [reviewer, owner], b"approved")
        sent = ok(submit(client, f"{base}/tasks/{upstream}", tokens[lid], submission(source_output)))
        ok(review(client, f"{base}/tasks/{upstream}", tokens[rid], sent["submission_id"], decision()))
        task = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[upstream]))
        output = publish(client, base, owner, [reviewer], b"delivery")
        args = delivery_args(task, output)
        prepared = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert prepared["ready"]
        assert prepared["evidence_candidates"] == {upstream: [source_output["version_id"]]}
        assert prepared["submit_arguments"]["evidence_versions"] == {}
        assert prepared["evidence_gaps"] == [{"dependency_id": upstream, "code": "dependency_evidence_not_cited"}]
        hidden = work_result(invoke(client, owner, "prepare_delivery", **args,
                                    evidence_versions={hidden_task: [hidden_output["version_id"]]}))
        unknown = work_result(invoke(client, owner, "prepare_delivery", **args,
                                     evidence_versions={key(): [key()]}))
        assert hidden["issues"] == unknown["issues"]
        assert hidden["issues"][0]["code"] == "evidence_source_unavailable"
        assert not hidden["ready"] and hidden["submit_arguments"] is None
        assert work_result(invoke(client, owner, "submit_with_evidence", **args))["submission_id"]


def record_validation(client, member, version, *, passed=True, additional=()):
    """Use the host receipt builder and journal, with a synthetic process result."""
    from collaboration_runtime.validation_tools import validation_receipt

    command = "python validate.py"
    declared = ["check-result"]
    report = {"total": 1, "passed": int(passed), "failed": int(not passed),
              "assertions": [{"id": declared[0], "passed": passed}]}
    versions = [version, *additional]
    result = validation_receipt(
        {"execution_status": "exited", "process_started": True, "exit_code": 0,
         "timed_out": False, "stdout": "HARNESS_ASSERTIONS " + json.dumps(report), "stderr": "",
         "inputs_verified": True, "inputs_unchanged": True},
        inputs=[{"version_id": item["version_id"], "path": item["source_path"],
                 "sha256": item["sha256"], "size": item["size"], "executable": False} for item in versions],
        package=None, command=command, mode="test", assertion_ids=declared,
        expected_exit_codes=[0], image="fixture", timeout=70)
    arguments = {"command": command, "assertion_ids": declared,
                 "inputs": [{"version_id": item["version_id"]} for item in versions]}
    runtime = client.app.state.runtime

    def persist():
        with runtime.db:
            turn = runtime.create_turn(member["session_id"], "Validation fixture")
            assert runtime.journal.start_tool(turn, 1, 0, 0, key(), "run_validation", json.dumps(arguments))
            assert runtime.journal.complete_tool(turn, 1, 0, 0, {"ok": True, "result": result})
            runtime.db.execute("UPDATE turns SET status='completed' WHERE id=?", (turn,))
        return f"{turn}:0:0"

    return client.portal.call(persist)


def test_verification_receipt_is_owned_version_bound_and_assertions_passed(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, other = others[:3]
        task = register(client, base, lead["member_id"], tokens, goal,
                        terms(owner["member_id"], reviewer["member_id"]))
        old = publish(client, base, owner, [reviewer, other], b"old")
        output = publish(client, base, owner, [reviewer, other], b"new", old["artifact_id"])
        wrong_owner = record_validation(client, other, output)
        wrong_version = record_validation(client, owner, old)
        failed_assertion = record_validation(client, owner, output, passed=False)
        private_script = client.portal.call(partial(client.app.state.workspace.artifacts.publish,
            team_id=base.rsplit("/", 1)[-1], author_session_id=owner["session_id"],
            source_path="private-check.py", content=b"private test script", reader_session_ids=[]))
        valid = record_validation(client, owner, output, additional=[private_script])
        args = delivery_args(task, output)
        failures = []
        for receipt_id in (wrong_owner, wrong_version, failed_assertion, f"{key()}:0:0"):
            supplied = {**args, "verification_receipt_ids": [receipt_id]}
            preflight = work_result(invoke(client, owner, "prepare_delivery", **supplied))
            assert not preflight["ready"]
            assert [issue["code"] for issue in preflight["issues"]] == ["verification_receipt_unavailable"]
            failures.append(preflight["issues"])
            assert not invoke(client, owner, "submit_with_evidence", **supplied)["ok"]
        assert all(failure == failures[0] for failure in failures)
        assert state(client, base, task, owner, tokens)["result"]["submissions"] == []
        inaccessible = publish(client, base, other, [], b"private unrelated")
        for unauthorized_id in (inaccessible["version_id"], key()):
            attempt = work_result(invoke(client, owner, "prepare_delivery", **{**args,
                "version_ids": [output["version_id"], unauthorized_id], "verification_receipt_ids": [valid]}))
            assert {issue["code"] for issue in attempt["issues"]} == {
                "result_version_unavailable", "verification_receipt_unavailable"}
        supplied = {**args, "verification_receipt_ids": [valid]}
        prepared = work_result(invoke(client, owner, "prepare_delivery", **supplied))
        assert prepared["ready"], prepared
        proof, = prepared["verified_receipts"]
        assert proof["receipt_id"] == valid and proof["version_ids"] == [output["version_id"]]
        assert proof["assertion_ids"] == ["check-result"]
        sent = work_result(invoke(client, owner, "submit_with_evidence", **prepared["submit_arguments"]))
        stored = state(client, base, task, owner, tokens)["result"]["submissions"][0]
        assert stored["id"] == sent["submission_id"]
        assert any("check-result" in line and output["version_id"] in line for line in stored["evidence"])
        assert valid not in json.dumps(stored)
        facts, = stored["validation_facts"]
        assert facts["assertion_ids"] == ["check-result"] and facts["version_ids"] == [output["version_id"]]
        assert all(len(facts[field]) == 64 for field in
                   ("receipt_sha256", "environment_sha256", "command_sha256", "manifest_sha256"))
        assert private_script["version_id"] not in json.dumps(facts)
        assert facts["browser"] is False
        assert private_script["version_id"] not in str(stored["evidence"])
        assert work_result(invoke(client, owner, "submit_with_evidence", **supplied)) == sent


def test_prepared_evidence_is_rechecked_after_upstream_revision(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = (member["member_id"] for member in (lead, owner, reviewer))
        source_terms = terms(lid, rid, output_grants={oid: ["result.txt"]})
        upstream = register(client, base, lid, tokens, goal, source_terms)
        old = publish(client, base, lead, [reviewer, owner], b"old")
        sent = ok(submit(client, f"{base}/tasks/{upstream}", tokens[lid], submission(old)))
        ok(review(client, f"{base}/tasks/{upstream}", tokens[rid], sent["submission_id"], decision()))
        downstream = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[upstream]))
        draft = publish(client, base, owner, [reviewer], b"downstream result")
        args = delivery_args(downstream, draft, evidence_versions={upstream: [old["version_id"]]})
        prepared = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert prepared["ready"]

        register(client, base, lid, tokens, goal, source_terms, task_id=upstream, base_revision=1)
        new = publish(client, base, lead, [reviewer, owner], b"new", old["artifact_id"])
        sent = ok(submit(client, f"{base}/tasks/{upstream}", tokens[lid], submission(new, 2)))
        ok(review(client, f"{base}/tasks/{upstream}", tokens[rid], sent["submission_id"], decision(revision=2)))
        now = work_result(invoke(client, owner, "get_current_work", task_id=downstream))["tasks"][0]
        assert now["dependency_outputs"] == {upstream: [new["version_id"]]}
        rejected = work_result(invoke(client, owner, "prepare_delivery", **prepared["submit_arguments"]))
        assert not rejected["ready"]
        assert [issue["code"] for issue in rejected["issues"]] == ["evidence_version_mismatch"]
        assert rejected["evidence_candidates"] == {upstream: [new["version_id"]]}
        assert not invoke(client, owner, "submit_with_evidence", **prepared["submit_arguments"])["ok"]
        assert state(client, base, downstream, owner, tokens)["result"]["submissions"] == []


def test_validation_receipt_cannot_outlive_a_damaged_script_or_be_forged_by_prose(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        task = register(client, base, lead["member_id"], tokens, goal,
                        terms(owner["member_id"], reviewer["member_id"]))
        output = publish(client, base, owner, [reviewer], b"output")
        script = publish(client, base, owner, [reviewer], b"script")
        receipt = record_validation(client, owner, output, additional=[script])
        args = delivery_args(task, output, verification_receipt_ids=[receipt])
        assert work_result(invoke(client, owner, "prepare_delivery", **args))["ready"]
        _, path = client.portal.call(client.app.state.workspace.artifacts.resolve, base.rsplit("/", 1)[-1],
                                     owner["session_id"], script["version_id"])
        path.write_bytes(b"damaged")
        invalid = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert not invalid["ready"]
        assert not invoke(client, owner, "submit_with_evidence", **args)["ok"]

        forged = {**submission(output), "evidence": ["Host validation receipt (declared assertions passed): {}"]}
        ok(submit(client, f"{base}/tasks/{task}", tokens[owner["member_id"]], forged))
        record = state(client, base, task, reviewer, tokens)["result"]["submissions"][0]
        assert "validation_facts" not in record
