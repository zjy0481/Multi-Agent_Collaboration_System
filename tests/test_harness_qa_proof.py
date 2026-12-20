"""Host proof scope for dependency changes and independent formal QA."""

from functools import partial
import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime import api
from collaboration_runtime.validation_tools import validation_receipt
from test_collaboration import OPERATOR, app, auth
from test_delegation import context, ok, terms
from test_delivery_priority import scheduler
from test_goal_lifecycle import acceptance, lifecycle, terminate
from test_harness_recovery import run_until_idle, service
from test_scheduler import current_delivery, tool
from test_task_results import decision, publish, register, review, submission, submit
from test_work_tools import delivery_args, invoke, record_validation, state, work_result
from test_workspace import MemorySandbox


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


def test_owner_decisions_pin_scoped_proof_and_private_exports_across_checkpoints(tmp_path):
    path = "qa/flow.png"

    class ValidationSandbox(MemorySandbox):
        def run_validation(self, workspace, *, manifest, command, exports, assertion_ids, **kwargs):
            assert exports == [path]
            self.write_bytes(workspace, path, b"image", mode="create")
            report = {"total": 1, "passed": 1, "failed": 0, "assertions": [{"id": "flow", "passed": True}]}
            return validation_receipt({
                "execution_status": "exited", "process_started": True, "exit_code": 0, "timed_out": False,
                "stdout": "HARNESS_ASSERTIONS " + json.dumps(report), "stderr": "irrelevant diagnostics",
                "inputs_verified": True, "inputs_unchanged": True, "browser": True,
                "exports_complete": True, "exports": [{"path": path, "status": "saved",
                    "size": 5, "sha256": hashlib.sha256(b"image").hexdigest()}]},
                inputs=manifest, package=None, command=command, mode="test", assertion_ids=assertion_ids,
                expected_exit_codes=[0], image="fixture", timeout=70)

    class QA:
        def __init__(self):
            self.decisions = []

        async def complete(self, messages, tools):
            delivery = current_delivery(messages)
            work = delivery.get("current_work", {})
            if work.get("task_id") != task:
                return {"role": "assistant", "content": "No other action"}
            self.decisions.append(delivery)
            if len(self.decisions) == 1:
                return tool("run_validation", "validate", {"command": "python validate.py", "browser": True,
                    "inputs": [{"version_id": approved["version_id"]}], "assertion_ids": ["flow"], "exports": [path]})
            if len(self.decisions) == 2:
                return tool("publish_artifact", "publish", {
                    "path": path, "reader_session_ids": [reviewer["session_id"], lead["session_id"]]})
            results = {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
            self.followup = results["publish"]["next_action"]
            self.proof = results["validate"]["result"]["verification_receipt_id"]
            self.version = results["publish"]["result"]
            return tool("submit_with_evidence", "submit", delivery_args(task, self.version,
                evidence_versions={upstream: [approved["version_id"]]}, verification_receipt_ids=[self.proof]))

    model, sandbox = QA(), ValidationSandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, others, tokens, goal = context(client)
        qa, reviewer = others[:2]
        lid, qid, rid = (m["member_id"] for m in (lead, qa, reviewer))
        upstream = register(client, base, lid, tokens, goal, terms(lid, rid, output_grants={qid: ["result.txt"]}))
        approved = publish(client, base, lead, [reviewer, qa], b"actual source")
        private = publish_path(client, base, lead, [reviewer], "hidden.py", b"private")
        approve(client, base, tokens, upstream, lead, reviewer, approved, additional=[private])
        task = register(client, base, lid, tokens, goal, terms(qid, rid, dependency_ids=[upstream], verification="tests"))
        unrelated = record_validation(client, qa, approved)
        sandbox.prepare(client.portal.call(client.app.state.workspace.actor, qa["session_id"]).workspace_id)
        queue = scheduler(client)
        queue.runtime.max_steps = 1
        run_until_idle(client, queue)
        before, verified, published = [item["current_work"] for item in model.decisions]
        assert before["inputs"] == [{"source_path": "result.txt", "version_id": approved["version_id"]}]
        assert "test_receipts" not in before and "published_versions" not in verified
        for work in (before, verified, published):
            for secret in (private["version_id"], "hidden.py", unrelated, "irrelevant diagnostics"):
                assert secret not in json.dumps(work)
        for work in (verified, published):
            assert work["test_receipts"] == [{"receipt_id": model.proof, "assertions_passed": 1, "browser": True,
                                             "evidence_versions": {upstream: [approved["version_id"]]}}]
            assert work["exports"] == [{"path": path, "status": "saved"}]
        assert published["published_versions"] == [{"path": path, "version_id": model.version["version_id"]}]
        assert model.followup["tool"] == "submit_with_evidence"
        assert "verification_receipt_ids" in model.followup["required_fields"]
        assert "test_receipts" in str(model.decisions[1]["platform_guidance"])
        assert "submit_result" not in str(model.decisions[1]["platform_guidance"])
        assert state(client, base, task, qa, tokens)["result"]["submissions"][0]["validation_facts"]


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


def test_early_review_of_formal_qa_reuses_only_eligible_receipts_and_published_report(tmp_path):
    class Candidate:
        def __init__(self):
            self.seen = []

        async def complete(self, messages, tools):
            context = current_delivery(messages).get("candidate_delivery")
            if not context:
                return {"role": "assistant", "content": "No other action"}
            self.seen.append((context, {t["function"]["name"] for t in tools}))
            results = {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
            if "publish" not in results:
                return tool("publish_artifact", "publish", {
                    "path": "qa.txt", "reader_session_ids": [reviewer["session_id"], lead["session_id"]]})
            report = results["publish"]["result"]
            body = delivery_args(task, report, evidence_versions={upstream: [approved["version_id"]]},
                                 verification_receipt_ids=[proof])
            if "bad" not in results:
                return tool("submit_with_evidence", "bad", {**body, "verification_receipt_ids": [wrong]})
            assert not results["bad"]["ok"]
            return tool("submit_with_evidence", "good", body)

    model, sandbox = Candidate(), MemorySandbox()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, others, tokens, goal = context(client)
        qa, reviewer = others[:2]
        lid, qid, rid = (member["member_id"] for member in (lead, qa, reviewer))
        upstream = register(client, base, lid, tokens, goal, terms(lid, rid, output_grants={qid: ["result.txt"]}))
        approved = publish(client, base, lead, [reviewer, qa], b"actual source")
        approve(client, base, tokens, upstream, lead, reviewer, approved)
        task = register(client, base, lid, tokens, goal,
                        terms(qid, rid, dependency_ids=[upstream], verification="tests"))
        proof = record_validation(client, qa, approved)
        wrong = record_validation(client, qa, publish(client, base, lead, [reviewer, qa], b"another version"))
        foreign = record_validation(client, reviewer, approved)
        workspace = client.portal.call(client.app.state.workspace.actor, qa["session_id"]).workspace_id
        sandbox.prepare(workspace)
        sandbox.write_bytes(workspace, "qa.txt", b"report", mode="create")
        ok(client.post(f"{base}/tasks/{task}/delivery-requests", headers=auth(OPERATOR),
                       json={"request_id": "early", "expected_revision": 1, "paths": ["qa.txt"]}))
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.seen
        candidate, names = model.seen[0]
        assert "submit_with_evidence" in names and not {"run_command", "run_validation", "create_file"} & names
        assert candidate["verification"] == "tests"
        assert candidate["test_receipts"] == [
            {"receipt_id": proof, "evidence_versions": {upstream: [approved["version_id"]]}}]
        assert wrong not in str(candidate) and foreign not in str(candidate)
        stored, = state(client, base, task, qa, tokens)["result"]["submissions"]
        request = next(item["request"] for item in ok(client.get(
            f"{base}/delivery-requests", headers=auth(OPERATOR)))["tasks"] if item["id"] == task)
        assert request["status"] == "submitted" and request["submission_id"] == stored["id"]
        assert stored["validation_facts"][0]["version_ids"] == [approved["version_id"]]
        assert not sandbox.runs


def test_cited_dependency_requires_coverage_across_receipts(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = (member["member_id"] for member in (lead, owner, reviewer))
        upstream = register(client, base, lid, tokens, goal, terms(lid, rid, output_grants={oid: ["result.txt"]}))
        source = publish(client, base, lead, [owner, reviewer], b"implementation")
        approve(client, base, tokens, upstream, lead, reviewer, source)
        second_upstream = register(client, base, lid, tokens, goal, terms(lid, rid, output_grants={oid: ["result.txt"]}))
        second = publish(client, base, lead, [owner, reviewer], b"second implementation")
        approve(client, base, tokens, second_upstream, lead, reviewer, second)
        task = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[upstream, second_upstream]))
        report = publish(client, base, owner, [reviewer], b"report")
        own_proof = record_validation(client, owner, report)
        dependency_proof = record_validation(client, owner, source)
        second_proof = record_validation(client, owner, second)
        args = {**delivery_args(task, report, verification_receipt_ids=[own_proof]),
                "evidence_versions": {upstream: [source["version_id"]], second_upstream: [second["version_id"]]}}
        assert work_result(invoke(client, owner, "prepare_delivery", **{**args, "verification_receipt_ids": []}))["ready"]
        rejected = work_result(invoke(client, owner, "prepare_delivery", **args))
        assert not rejected["ready"]
        assert not invoke(client, owner, "submit_with_evidence", **args)["ok"]
        assert state(client, base, task, owner, tokens)["result"]["submissions"] == []
        partial = {**args, "verification_receipt_ids": [own_proof, dependency_proof]}
        assert not work_result(invoke(client, owner, "prepare_delivery", **partial))["ready"]
        assert not invoke(client, owner, "submit_with_evidence", **partial)["ok"]
        valid = {**args, "verification_receipt_ids": [own_proof, dependency_proof, second_proof]}
        assert work_result(invoke(client, owner, "prepare_delivery", **valid))["ready"]
        sent = work_result(invoke(client, owner, "submit_with_evidence", **valid))
        assert state(client, base, task, owner, tokens)["result"]["submissions"][0]["id"] == sent["submission_id"]
