"""Host proof scope for dependency changes and independent formal QA."""

from functools import partial

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime import api
from test_collaboration import OPERATOR, app
from test_delegation import context, ok, terms
from test_goal_lifecycle import acceptance, lifecycle, terminate
from test_task_results import decision, publish, register, review, submission, submit
from test_work_tools import delivery_args, invoke, record_validation, state, work_result


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch):
    monkeypatch.setattr(api, "read_llm_config", lambda: {})
    monkeypatch.setattr(api.SearchClient, "from_env", lambda: None)


def approve(client, base, tokens, task, owner, reviewer, version, revision=1, *, additional=()):
    path = f"{base}/tasks/{task}"
    body = submission(version, revision)
    body["version_ids"].extend(item["version_id"] for item in additional)
    sent = ok(submit(client, path, tokens[owner["member_id"]], body))
    ok(review(client, path, tokens[reviewer["member_id"]], sent["submission_id"], decision(revision=revision)))


def publish_path(client, base, author, readers, path, content, artifact_id=None):
    return client.portal.call(partial(client.app.state.workspace.artifacts.publish,
                                      team_id=base.rsplit("/", 1)[-1], author_session_id=author["session_id"],
                                      source_path=path, content=content, artifact_id=artifact_id,
                                      reader_session_ids=[reader["session_id"] for reader in readers]))


@pytest.mark.parametrize("same_artifact, new_path", [(True, "result.txt"), (False, "result.txt"),
                                                     (False, "implementation-v2.txt")])
def test_receipt_cannot_rebind_omitted_dependency_after_approved_replacement(tmp_path, same_artifact, new_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = (member["member_id"] for member in (lead, owner, reviewer))
        source_terms = terms(lid, rid, output_grants={oid: ["result.txt"]})
        upstream = register(client, base, lid, tokens, goal, source_terms)
        old = publish(client, base, lead, [reviewer, owner], b"old dependency")
        auxiliary = publish_path(client, base, lead, [owner, reviewer], "auxiliary.txt", b"auxiliary check script")
        approve(client, base, tokens, upstream, lead, reviewer, old, additional=[auxiliary])
        downstream = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[upstream]))
        output = publish(client, base, owner, [reviewer], b"downstream report")
        stale_receipt = record_validation(client, owner, output, additional=[old])
        independent_receipt = record_validation(client, owner, output, additional=[auxiliary])
        stale_args = delivery_args(downstream, output, verification_receipt_ids=[stale_receipt])
        assert work_result(invoke(client, owner, "prepare_delivery", **stale_args))["ready"]

        newer_terms = {**source_terms, "output_grants": {oid: [new_path]}}
        register(client, base, lid, tokens, goal, newer_terms, task_id=upstream, base_revision=1)
        new = publish_path(client, base, lead, [owner, reviewer], new_path, b"new dependency",
                           old["artifact_id"] if same_artifact else None)
        approve(client, base, tokens, upstream, lead, reviewer, new, revision=2)
        current = work_result(invoke(client, owner, "get_current_work", task_id=downstream))["tasks"][0]
        assert current["dependency_outputs"] == {upstream: [new["version_id"]]}

        rejected = work_result(invoke(client, owner, "prepare_delivery", **stale_args))
        assert not rejected["ready"]
        assert [issue["code"] for issue in rejected["issues"]] == ["verification_receipt_unavailable"]
        assert not invoke(client, owner, "submit_with_evidence", **stale_args)["ok"]
        assert state(client, base, downstream, owner, tokens)["result"]["submissions"] == []

        # The auxiliary script was raw-readable but never in the task's formal handoff.
        independent_args = delivery_args(downstream, output, verification_receipt_ids=[independent_receipt])
        assert work_result(invoke(client, owner, "prepare_delivery", **independent_args))["ready"]
        fresh = record_validation(client, owner, output, additional=[new])
        fresh_args = delivery_args(downstream, output, verification_receipt_ids=[independent_receipt, fresh])
        prepared = work_result(invoke(client, owner, "prepare_delivery", **fresh_args))
        assert prepared["ready"]
        sent = work_result(invoke(client, owner, "submit_with_evidence", **fresh_args))
        stored = state(client, base, downstream, owner, tokens)["result"]["submissions"][0]
        assert stored["id"] == sent["submission_id"]
        assert len(stored["validation_facts"]) == 2
        assert all(fact["version_ids"] == [output["version_id"]] for fact in stored["validation_facts"])

        # An exact retry of the accepted request keeps the original dependency basis.
        register(client, base, lid, tokens, goal, newer_terms, task_id=upstream, base_revision=2)
        latest = publish_path(client, base, lead, [owner, reviewer], new_path, b"third dependency version",
                              new["artifact_id"])
        approve(client, base, tokens, upstream, lead, reviewer, latest, revision=3)
        assert work_result(invoke(client, owner, "submit_with_evidence", **fresh_args)) == sent
        assert len(state(client, base, downstream, owner, tokens)["result"]["submissions"]) == 1


def test_receipt_cannot_use_wrong_edition_of_fixed_input(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        old = publish(client, base, lead, [owner, reviewer], b"old pinned input")
        current = publish(client, base, lead, [owner, reviewer], b"exact pinned input", old["artifact_id"])
        task = register(client, base, lead["member_id"], tokens, goal,
                        terms(owner["member_id"], reviewer["member_id"], input_version_ids=[current["version_id"]]))
        output = publish(client, base, owner, [reviewer], b"result")
        wrong = record_validation(client, owner, output, additional=[old])
        right = record_validation(client, owner, output, additional=[current])
        args = delivery_args(task, output, verification_receipt_ids=[wrong])
        rejected = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert not rejected["ready"]
        assert [issue["code"] for issue in rejected["issues"]] == ["verification_receipt_unavailable"]
        assert not invoke(client, owner, "submit_with_evidence", **args)["ok"]
        assert work_result(invoke(client, owner, "prepare_delivery", **{**args, "verification_receipt_ids": [right]}))["ready"]



def test_revised_task_rejects_replaced_fixed_input_but_reuses_exact_proofs(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        old = publish_path(client, base, lead, [owner, reviewer], "old.txt", b"old")
        new = publish_path(client, base, lead, [owner, reviewer], "new.txt", b"new")
        auxiliary = publish_path(client, base, lead, [owner, reviewer], "check.txt", b"script")
        original = terms(owner["member_id"], reviewer["member_id"], input_version_ids=[old["version_id"]])
        task = register(client, base, lead["member_id"], tokens, goal, original)
        output = publish(client, base, owner, [reviewer], b"result")
        stale = record_validation(client, owner, output, additional=[old])
        fresh = record_validation(client, owner, output, additional=[new])
        independent = record_validation(client, owner, output, additional=[auxiliary])
        revised = {**original, "input_version_ids": [new["version_id"]]}
        register(client, base, lead["member_id"], tokens, goal, revised, task_id=task, base_revision=1)
        args = {**delivery_args(task, output, verification_receipt_ids=[stale]), "expected_revision": 2}
        rejected = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert not rejected["ready"]
        assert "verification_receipt_unavailable" in {i["code"] for i in rejected["issues"]}
        assert not invoke(client, owner, "submit_with_evidence", **args)["ok"]
        assert state(client, base, task, owner, tokens)["result"]["submissions"] == []
        for proof in (fresh, independent):
            assert work_result(invoke(client, owner, "prepare_delivery", **{**args, "verification_receipt_ids": [proof]}))["ready"]
        # A historical version made current again remains an exact, valid input.
        register(client, base, lead["member_id"], tokens, goal, original, task_id=task, base_revision=2)
        restored = {**args, "expected_revision": 3}
        assert work_result(invoke(client, owner, "prepare_delivery", **restored))["ready"]
        register(client, base, lead["member_id"], tokens, goal, revised, task_id=task, base_revision=3)
        valid = {**args, "expected_revision": 4, "verification_receipt_ids": [fresh, independent]}
        sent = work_result(invoke(client, owner, "submit_with_evidence", **valid))
        assert work_result(invoke(client, owner, "submit_with_evidence", **valid)) == sent


@pytest.mark.parametrize("replacement_is_fixed", [False, True])
def test_receipt_rejects_removed_dependency_across_task_revisions(tmp_path, replacement_is_fixed):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = (member["member_id"] for member in (lead, owner, reviewer))
        source_terms = terms(lid, rid, output_grants={oid: ["result.txt"]})
        source_a = register(client, base, lid, tokens, goal, source_terms)
        source_b = register(client, base, lid, tokens, goal, source_terms)
        old = publish(client, base, lead, [owner, reviewer], b"dependency A")
        new = publish(client, base, lead, [owner, reviewer], b"dependency B")
        auxiliary = publish_path(client, base, lead, [owner, reviewer], "check.py", b"auxiliary script")
        approve(client, base, tokens, source_a, lead, reviewer, old, additional=[auxiliary])
        approve(client, base, tokens, source_b, lead, reviewer, new)

        formal_a = terms(oid, rid, dependency_ids=[source_a])
        formal_b = terms(oid, rid, dependency_ids=[source_b])
        fixed_a = terms(oid, rid, input_version_ids=[old["version_id"]])
        fixed_b = terms(oid, rid, input_version_ids=[new["version_id"]])
        task = register(client, base, lid, tokens, goal, formal_a)
        output = publish(client, base, owner, [reviewer], b"downstream report")
        proof_a = record_validation(client, owner, output, additional=[old])
        proof_b = record_validation(client, owner, output, additional=[new])
        independent = record_validation(client, owner, output, additional=[auxiliary])
        args = delivery_args(task, output)
        original = {**args, "verification_receipt_ids": [proof_a, independent]}
        sent = work_result(invoke(client, owner, "submit_with_evidence", **original))
        ok(review(client, f"{base}/tasks/{task}", tokens[rid], sent["submission_id"], decision()))
        assert state(client, base, task, owner, tokens)["status"] == "accepted"

        # Both handoff kinds can replace or legally restore the exact same input.
        history = [(original, sent)]
        revisions = [(fixed_b if replacement_is_fixed else formal_b, proof_b, proof_a),
                     (fixed_a, proof_a, proof_b), (formal_a, proof_a, proof_b),
                     (formal_b, proof_b, proof_a)]
        for revision, (current_terms, current_proof, retired_proof) in enumerate(revisions, 2):
            register(client, base, lid, tokens, goal, current_terms, task_id=task, base_revision=revision - 1)
            before = state(client, base, task, owner, tokens)
            assert before["status"] == "ready"
            stale = {**args, "expected_revision": revision, "verification_receipt_ids": [retired_proof]}
            rejected = work_result(invoke(client, owner, "prepare_delivery", **stale))
            assert not rejected["ready"]
            assert [issue["code"] for issue in rejected["issues"]] == ["verification_receipt_unavailable"]
            assert not invoke(client, owner, "submit_with_evidence", **stale)["ok"]
            assert state(client, base, task, owner, tokens) == before

            # A raw-readable but ungranted companion is still a legitimate test script.
            valid = {**args, "expected_revision": revision,
                     "verification_receipt_ids": [current_proof, independent]}
            prepared = work_result(invoke(client, owner, "prepare_delivery", **valid))
            assert prepared["ready"], prepared["issues"]
            sent = work_result(invoke(client, owner, "submit_with_evidence", **valid))
            ok(review(client, f"{base}/tasks/{task}", tokens[rid], sent["submission_id"], decision(revision=revision)))
            history.append((valid, sent))
            for previous, receipt in history:
                assert work_result(invoke(client, owner, "submit_with_evidence", **previous)) == receipt
            after = state(client, base, task, owner, tokens)
            assert after["status"] == "accepted"
            assert len(after["result"]["submissions"]) == revision


def test_independent_qa_receipt_covers_explicit_approved_dependency_without_report(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        qa, reviewer = others[:2]
        lid, qid, rid = (member["member_id"] for member in (lead, qa, reviewer))
        source_terms = terms(lid, rid, output_grants={qid: ["result.txt"]})
        upstream = register(client, base, lid, tokens, goal, source_terms)
        approved = publish(client, base, lead, [reviewer, qa], b"approved implementation")
        ungranted = publish_path(client, base, lead, [qa, reviewer], "internal.txt", b"ungranted output")
        approve(client, base, tokens, upstream, lead, reviewer, approved, additional=[ungranted])
        unrelated_task = register(client, base, lid, tokens, goal, source_terms)
        unrelated = publish(client, base, lead, [reviewer, qa], b"unrelated approved implementation")
        approve(client, base, tokens, unrelated_task, lead, reviewer, unrelated)

        task = register(client, base, lid, tokens, goal, terms(qid, rid, dependency_ids=[upstream]))
        proof = record_validation(client, qa, approved)
        unrelated_proof = record_validation(client, qa, unrelated)
        ungranted_proof = record_validation(client, qa, ungranted)
        wrong_owner_proof = record_validation(client, reviewer, approved)
        report = publish(client, base, qa, [reviewer], b"independent QA report after testing")
        args = delivery_args(task, report, verification_receipt_ids=[proof])

        for negative in (
            args,
            {**args, "evidence_versions": {unrelated_task: [unrelated["version_id"]]},
             "verification_receipt_ids": [unrelated_proof]},
            {**args, "evidence_versions": {upstream: [ungranted["version_id"]]},
             "verification_receipt_ids": [ungranted_proof]},
            {**args, "evidence_versions": {upstream: [approved["version_id"]]},
             "verification_receipt_ids": [wrong_owner_proof]},
        ):
            rejected = work_result(invoke(client, qa, "prepare_delivery", **negative))
            assert not rejected["ready"]
            assert "verification_receipt_unavailable" in {issue["code"] for issue in rejected["issues"]}
            assert not invoke(client, qa, "submit_with_evidence", **negative)["ok"]

        cited = {**args, "evidence_versions": {upstream: [approved["version_id"]]}}
        prepared = work_result(invoke(client, qa, "prepare_delivery", **cited))
        assert prepared["ready"], prepared["issues"]
        verified, = prepared["verified_receipts"]
        assert verified["version_ids"] == [approved["version_id"]]
        sent = work_result(invoke(client, qa, "submit_with_evidence", **cited))
        stored = state(client, base, task, reviewer, tokens)["result"]["submissions"][0]
        assert stored["id"] == sent["submission_id"]
        fact, = stored["validation_facts"]
        assert fact["version_ids"] == [approved["version_id"]]
        assert report["version_id"] not in fact["version_ids"]
        ok(review(client, f"{base}/tasks/{task}", tokens[rid], sent["submission_id"], decision()))
        assert state(client, base, task, qa, tokens)["status"] == "accepted"
        assert work_result(invoke(client, qa, "submit_with_evidence", **cited)) == sent

        # The QA report is an internal accepted task. The verified upstream
        # file is final, the untested companion file must remain uncovered.
        ok(acceptance(client, base, tokens[lid], goal, 1, [("交付", upstream)]))
        final_ids = [approved["version_id"], ungranted["version_id"]]
        ok(terminate(client, base, tokens[lid], goal, 2, "completed", final_version_ids=final_ids))
        terminal = lifecycle(client, base, OPERATOR, goal)["terminal"]
        assert terminal["frozen"]["validation_summary"] == {
            "checks": 1, "assertions": 1, "browser_checks": 0, "covered_versions": 1}
        assert "frozen" not in lifecycle(client, base, tokens[qid], goal)["terminal"]
        assert "validation_summary" not in lifecycle(client, base, tokens[lid], goal)["terminal"]["frozen"]
