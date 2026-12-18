"""Persist follow-through before waiting for the first upstream task."""
from fastapi.testclient import TestClient

from test_collaboration import OPERATOR, app, auth, send, snapshot
from test_delegation import action, confirm_all, context, create, key, ok, terms
from test_goal_lifecycle import acceptance, lifecycle, terminate
from test_harness_qa_proof import approve
from test_harness_recovery import run_until_idle, service
from test_delivery_priority import scheduler
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import publish, register, submission, submit
from test_work_handoffs import age_exhaustion, rows, sweep
from test_work_tools import delivery_args, invoke, record_validation, state, work_result


def software_plan(goal, lead, others):
    lid, dev, qa, release = [m["member_id"] for m in [lead, *others[:3]]]
    return {"request_id": key(), "goal_id": goal, "expected_revision": 1, "items": [
        {"key": "code", "name": "实现", "terms": terms(dev, lid, output_grants={qa: ["result.txt"]})},
        {"key": "tests", "name": "独立验证", "depends_on": ["code"],
         "terms": terms(qa, lid, verification="tests", output_grants={release: ["result.txt"]})},
        {"key": "package", "name": "打包发布", "depends_on": ["tests"], "terms": terms(release, lid)},
    ]}


def bind(client, base, lead, tokens, goal, index):
    token = tokens[lead["member_id"]]
    plan = lifecycle(client, base, token, goal)["delivery_plan"]
    row = plan[index]
    assert row["state"] == "confirming"
    proposal = row["proposal_id"]
    # Planning never silently confirms or registers on a member's behalf.
    assert action(client, proposal, token, "assign").status_code == 409
    confirm_all(client, proposal, {lead["member_id"]: token, **tokens})
    return ok(action(client, proposal, token, "assign"))["task_id"]


def test_plan_survives_restart_before_approvals_and_preserves_commitments(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        request = software_plan(goal, lead, others)
        assert not invoke(client, others[0], "plan_delivery", **request)["ok"]
        planned = work_result(invoke(client, lead, "plan_delivery", **request))
        assert planned == work_result(invoke(client, lead, "plan_delivery", **request))
        assert [item["state"] for item in planned["items"]] == ["confirming", "waiting_registration", "waiting_registration"]
        assert "delivery_plan" not in lifecycle(client, base, tokens[others[2]["member_id"]], goal)
        assert "terms" not in str(lifecycle(client, base, OPERATOR, goal)["delivery_plan"])
        assert not invoke(client, lead, "plan_delivery", **{**request, "request_id": key()})["ok"]
    with TestClient(app(tmp_path)) as client:
        lid = lead["member_id"]
        code = bind(client, base, lead, tokens, goal, 0)
        tests = bind(client, base, lead, tokens, goal, 1)
        package = bind(client, base, lead, tokens, goal, 2)
        assert state(client, base, package, lead, tokens)["terms"]["dependency_ids"] == [tests]
        assert state(client, base, tests, lead, tokens)["terms"]["dependency_ids"] == [code]
        assert state(client, base, package, lead, tokens)["status"] == "waiting_dependencies"
        active = ok(client.get(base + "/activity", headers=auth(OPERATOR)))
        source = lifecycle(client, base, tokens[lid], goal)["goal"]["source_message_id"]
        rows = active["workflow"][source]["delivery_plan"]
        assert rows[2]["status"] == "waiting_dependencies"
        assert "proposal_id" not in rows[0] and "task_id" not in rows[0]
        v = publish(client, base, others[0], [lead, others[1]], b"source")
        approve(client, base, tokens, code, others[0], lead, v)
        ok(acceptance(client, base, tokens[lid], goal, 1, [("源文件", code)]))
        preview = lifecycle(client, base, tokens[lid], goal)["close_preview"]
        assert not preview["confirmation"] and len(preview["blockers"]) == 2
        assert terminate(client, base, tokens[lid], goal, 2, "completed",
                         final_version_ids=[v["version_id"]]).status_code == 409
        report = publish(client, base, others[1], [lead, others[2]], b"verified")
        args = delivery_args(tests, report, evidence_versions={code: [v["version_id"]]},
                             verification_receipt_ids=[record_validation(client, others[1], v)])
        work_result(invoke(client, others[1], "submit_with_evidence", **args))
        assert state(client, base, tests, lead, tokens)["status"] == "pending_review"


def test_validation_term_prohibits_prose_only_or_unrelated_evidence(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        dev, qa = others[:2]
        lid, qid = lead["member_id"], qa["member_id"]
        code = register(client, base, lid, tokens, goal,
                        terms(dev["member_id"], lid, output_grants={qid: ["result.txt"]}))
        v = publish(client, base, dev, [lead, qa], b"source")
        approve(client, base, tokens, code, dev, lead, v)
        test = register(client, base, lid, tokens, goal, terms(qid, lid, dependency_ids=[code], verification="tests"))
        report = publish(client, base, qa, [lead], b"test notes only")
        direct = submit(client, f"{base}/tasks/{test}", tokens[qid], submission(report))
        assert direct.status_code == 422 and "validation" in direct.text.lower()
        for receipts in ([], [record_validation(client, qa, report)]):
            args = delivery_args(test, report, verification_receipt_ids=receipts)
            assert not work_result(invoke(client, qa, "prepare_delivery", **args))["ready"]
            assert not invoke(client, qa, "submit_with_evidence", **args)["ok"]
        assert state(client, base, test, lead, tokens)["status"] == "ready"


def test_counterproposal_and_task_revision_preserve_required_checks_and_dependencies(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        request = software_plan(goal, lead, others)
        work_result(invoke(client, lead, "plan_delivery", **request))
        code = bind(client, base, lead, tokens, goal, 0)
        token = tokens[lead["member_id"]]
        proposal = lifecycle(client, base, token, goal)["delivery_plan"][1]["proposal_id"]
        contract = request["items"][1]["terms"]
        assert action(client, proposal, token, "counter", terms=contract).status_code == 422
        no_test = {**contract, "dependency_ids": [code]}
        del no_test["verification"]
        assert action(client, proposal, token, "counter", terms=no_test).status_code == 422
        qa = bind(client, base, lead, tokens, goal, 1)
        weakened = invoke(client, lead, "create_proposal", request_id=key(), goal_id=goal, task_id=qa,
                          base_revision=1, terms=no_test)
        assert not weakened["ok"] and weakened["status"] == 422
        improved = invoke(client, lead, "create_proposal", request_id=key(), goal_id=goal, task_id=qa,
                          base_revision=1, terms={**contract, "dependency_ids": [code],
                                                 "acceptance_criteria": ["two checks"]})
        assert improved["ok"]


def test_rejected_planned_proposal_gets_a_fresh_obligation_and_keeps_qa_required(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        contract = software_plan(goal, lead, others)
        work_result(invoke(client, lead, "plan_delivery", **contract))
        bind(client, base, lead, tokens, goal, 0)
        token = tokens[lead["member_id"]]
        proposal = lifecycle(client, base, token, goal)["delivery_plan"][1]["proposal_id"]
        ok(action(client, proposal, tokens[others[1]["member_id"]], "reject", reason="need clearer checks"))
        request = {**contract, "request_id": key(), "items": [contract["items"][1]]}
        bad = {**request["items"][0]["terms"]}
        del bad["verification"]
        weakened = invoke(client, lead, "plan_delivery", **{**request, "items": [{**request["items"][0], "terms": bad}]})
        assert not weakened["ok"]
        updated = work_result(invoke(client, lead, "plan_delivery", **request))
        assert updated["items"][1]["proposal_id"] != proposal
        assert updated["items"][2]["state"] == "waiting_registration"


def test_scope_is_supplied_for_member_tool_without_granting_confirmation(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        args = dict(request_id=key(), goal_id=goal, terms=terms(others[0]["member_id"], lead["member_id"]))
        result = work_result(invoke(client, lead, "create_proposal", **args))
        assert result == work_result(invoke(client, lead, "create_proposal", **args))
        assert len(result["pending_member_ids"]) == 2


def test_invalid_graph_is_atomic_and_leaves_no_proposal(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        request = software_plan(goal, lead, others)
        request["items"][1]["depends_on"] = ["missing"]
        result = invoke(client, lead, "plan_delivery", **request)
        assert not result["ok"] and "depend" in str(result).lower()
        assert not work_result(invoke(client, lead, "list_delegation", goal_id=goal))["proposals"]


def test_registered_plan_wakes_lead_once_for_missing_acceptance(tmp_path):
    calls = []

    class Lead:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p["delivery"]["purpose"] == "goal.plan":
                calls.append(p)
                return tool("update_goal_acceptance", "agree", {
                    "request_id": key(), "goal_id": goal, "expected_revision": 1,
                    "required_deliveries": [{"name": "交付", "task_id": task}]})
            return {"role": "assistant", "content": "Noted"}

    with TestClient(service(tmp_path, Lead(), Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        request = software_plan(goal, lead, others)
        request["items"] = request["items"][:1]
        work_result(invoke(client, lead, "plan_delivery", **request))
        task = bind(client, base, lead, tokens, goal, 0)
    with TestClient(service(tmp_path, Lead(), Sandbox())) as client:
        queue = scheduler(client)
        for _ in range(3):
            queue.runtime.recovery.next_sweep = 0
            run_until_idle(client, queue)
        assert len(calls) == 1
        assert lifecycle(client, base, tokens[lead["member_id"]], goal)["acceptance"]["required_deliveries"][0]["task_id"] == task


def test_rejected_last_unplanned_proposal_wakes_lead_once_across_restart(tmp_path):
    visits = []

    class Lead:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p.get("plan_action") and messages[-1]["role"] == "user":
                visits.append(p["plan_action"])
                return tool("create_proposal", "replace", {"request_id": key(), "goal_id": goal, "terms": value})
            return {"role": "assistant", "content": "Noted"}

    with TestClient(service(tmp_path, Lead(), Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        member = others[0]["member_id"]
        value = terms(member, lead["member_id"])
        draft = create(client, base, tokens[lead["member_id"]], goal, value)
        ok(action(client, draft["proposal_id"], tokens[member], "reject", reason="Clarify scope"))
    with TestClient(service(tmp_path, Lead(), Sandbox())) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert len(visits) == 1 and visits[0]["needs_handoff"]
        assert len(rows(client, queue, "SELECT * FROM delegation_proposals")) == 2
        assert not rows(client, queue, "SELECT * FROM delegation_tasks")


def test_repeatedly_rejected_replacements_have_a_finite_goal_budget(tmp_path):
    visits = []

    class Lead:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p.get("plan_action") and messages[-1]["role"] == "user":
                visits.append(p["plan_action"]["signature"])
                return tool("plan_delivery", "replace", {**contract, "request_id": key()})
            return {"role": "assistant", "content": "Noted"}

    model = Lead()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        contract = software_plan(goal, lead, others)
        contract["items"] = contract["items"][:1]
        work_result(invoke(client, lead, "plan_delivery", **contract))
        for _ in range(4):
            current = lifecycle(client, base, tokens[lead["member_id"]], goal)["delivery_plan"][0]
            assert current["state"] == "confirming"
            ok(action(client, current["proposal_id"], tokens[others[0]["member_id"]], "reject", reason="Too broad"))
            queue = scheduler(client)
            queue.runtime.recovery.next_sweep = 0
            run_until_idle(client, queue)
        assert len(visits) == len(set(visits)) == 3
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue = scheduler(client)
        age_exhaustion(client, queue)
        sweep(client, queue)
        assert rows(client, queue, "SELECT outcome FROM goal_terminal_facts") == [{"outcome": "failed"}]
        assert len(visits) == 3


def test_clarification_returns_to_the_same_plan_obligation_after_restart(tmp_path):
    visits = []

    class Lead:
        async def complete(self, messages, tools):
            p = current_delivery(messages)
            if p.get("plan_action"):
                visits.append(p["plan_action"]["signature"])
                if not p.get("answers"):
                    return tool("ask_human", "ask", {"source_message_id": p["message"]["id"], "text": "如何验收？"})
                return tool("update_goal_acceptance", "agree", {
                    "request_id": key(), "goal_id": goal, "expected_revision": 1,
                    "required_deliveries": [{"name": p["answers"][-1]["text"], "task_id": task}]})
            return {"role": "assistant", "content": "Noted"}

    with TestClient(service(tmp_path, Lead(), Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        request = software_plan(goal, lead, others)
        request["items"] = request["items"][:1]
        work_result(invoke(client, lead, "plan_delivery", **request))
        task = bind(client, base, lead, tokens, goal, 0)
        run_until_idle(client, scheduler(client))
        question, = snapshot(client, base, OPERATOR)["questions"]
    with TestClient(service(tmp_path, Lead(), Sandbox())) as client:
        send(client, base, OPERATOR, request_id=key(), text="演示版", reply_to=question["question_id"])
        run_until_idle(client, scheduler(client))
        assert len(visits) == 2 and visits[0] == visits[1]
        acceptance = lifecycle(client, base, tokens[lead["member_id"]], goal)["acceptance"]
        assert acceptance["required_deliveries"][0]["name"] == "演示版"
