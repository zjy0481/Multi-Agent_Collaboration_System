"""Drive the fund roles through the same tool adapters used by model turns."""
import json

from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.artifacts import ArtifactError
from collaboration_runtime.teams import LeadDecision
from test_collaboration import Model, OPERATOR, ROOT, auth, send
from test_delegation import key, ok, terms
from test_task_results import decision
from test_workspace import MemorySandbox


def exercise_strategy_handoff(state_dir, *, run_docker=False, check_with_model=None):
    async def bootstrap(_roles):
        return LeadDecision(role_id="fund_manager", reason="Coordinates the fund.")

    roster_path = (ROOT / "test samples" / "scenario_3_securities_fund 2" / "01_role_initialization.md")
    application = create_app(model=Model(), sandbox=None if run_docker else MemorySandbox(),
                             bootstrap=bootstrap, state_dir=state_dir,
                             operator_token=OPERATOR, schedule=False)
    with TestClient(application) as client:
        team = ok(client.post("/v1/teams", headers=auth(OPERATOR), json={
            "request_id": key(), "roster": roster_path.read_text(encoding="utf-8"),
        }))
        base = f"/v1/teams/{team['team_id']}"
        roles = {member["role_id"]: member for member in team["members"]}
        lead, author, reviewer, downstream = "fund_manager", "research", "risk", "marketing"
        dispatcher, owner, risk, writer = (roles[role]["member_id"] for role in (lead, author, reviewer, downstream))
        sessions = {role: member["session_id"] for role, member in roles.items()}
        assignment = send(client, base, OPERATOR, request_id=key(), kind="assignment",
                          text="Prepare a simulated proposal and a client explanation.")

        def invoke(role, name, *, workspace=False, **args):
            service = application.state.workspace.execute if workspace else application.state.collaboration.execute_tool
            return client.portal.call(service, sessions[role], name, json.dumps(args))

        def use(role, name, **args):
            response = invoke(role, name, **args)
            assert response["ok"], response
            return response["result"]

        def register(value, roles_to_confirm, **revision):
            scope = revision or {"scope_id": key()}
            proposal = use(lead, "create_proposal", request_id=key(), goal_id=goal, terms=value, **scope)
            for role in roles_to_confirm:
                use(role, "confirm_proposal", request_id=key(), proposal_id=proposal["proposal_id"], expected_version=1)
            return use(lead, "update_task" if revision else "assign_task", request_id=key(),
                       proposal_id=proposal["proposal_id"], expected_version=1)["task_id"]

        def publish(role, path, readers, **extra):
            return use(role, "publish_artifact", workspace=True, path=path,
                       reader_session_ids=[sessions[item] for item in readers], **extra)

        def submit(role, task, revision, version, **extra):
            return invoke(role, "submit_result", request_id=key(), task_id=task, expected_revision=revision,
                          version_ids=[version], evidence=["Checked the saved document"], **extra)

        goal = use(lead, "register_goal", request_id=key(), source_message_id=assignment["message_id"])["goal_id"]
        path = "proposal.md"
        upstream = register(terms(owner, risk), (lead, author, reviewer))
        limited = use(lead, "check_task_handoff", upstream_task_id=upstream, member_ids=[writer])
        assert limited["state"] == "needs_access" and limited["missing_link_access"] == [writer]
        assert invoke(downstream, "check_task_handoff", upstream_task_id=upstream)["status"] == 404
        bad_link = invoke(lead, "create_proposal", request_id=key(), goal_id=goal, scope_id=key(),
                          terms=terms(writer, dispatcher, dependency_ids=[upstream]))
        assert bad_link["status"] == 404 and "check_task_handoff" in bad_link["error"]

        register(terms(owner, risk, output_grants={writer: [path]}), (lead, author, reviewer),
                 task_id=upstream, base_revision=1)
        use(author, "create_file", workspace=True, path=path, content="Simulated fee: 21 orders.")
        limited_preview = publish(author, path, [lead, reviewer])
        input_check = use(lead, "check_task_handoff", upstream_task_id=upstream, member_ids=[writer],
                          input_version_ids=[limited_preview["version_id"]])
        assert input_check["missing_link_access"] == []
        assert input_check["missing_input_access"] == {writer: [limited_preview["version_id"]]}
        assert invoke(downstream, "read_artifact", workspace=True, version_id=limited_preview["version_id"])["ok"] is False
        denied = invoke(downstream, "check_task_handoff", upstream_task_id=upstream, member_ids=[risk])
        absent = invoke(downstream, "check_task_handoff", upstream_task_id=key(), member_ids=[risk])
        assert denied == absent and denied["status"] == 404 and denied["error"] == "Task not found"
        assert "omit member_ids" in denied["next_action"] and "dispatcher" in denied["next_action"]
        assert use(downstream, "check_task_handoff", upstream_task_id=upstream)["state"] == "waiting_approval"

        v1 = publish(author, path, [lead, reviewer, downstream], artifact_id=limited_preview["artifact_id"])
        handoff = use(lead, "check_task_handoff", upstream_task_id=upstream, member_ids=[writer],
                      input_version_ids=[v1["version_id"]])
        assert handoff["state"] == "waiting_approval" and not handoff["missing_input_access"]
        assert "evidence_versions" not in handoff
        downstream_task = register(terms(writer, dispatcher), (lead, downstream))
        use(lead, "update_goal_acceptance", goal_id=goal, request_id=key(), expected_revision=1,
            required_deliveries=[{"name": "Proposal", "task_id": upstream},
                                 {"name": "Client explanation", "task_id": downstream_task}])
        assert use(downstream, "read_artifact", workspace=True, version_id=v1["version_id"])["content"].endswith("21 orders.")
        use(downstream, "create_file", workspace=True, path="client.md", content="Draft based on 21 orders.")
        draft = publish(downstream, "client.md", [lead])
        early = submit(downstream, downstream_task, 1, draft["version_id"], evidence_versions={upstream: [v1["version_id"]]})
        assert early["status"] == 409 and "check_task_handoff" in early["error"]

        # Explicit preview selection is atomic with submission and does not expose other files.
        use(author, "create_file", workspace=True, path="private.md", content="Private evidence")
        private = publish(author, "private.md", [lead, reviewer])
        use(reviewer, "create_file", workspace=True, path="foreign.md", content="Reviewer-authored")
        foreign = publish(reviewer, "foreign.md", [lead, author])
        preview_url = f"/v1/artifacts/{v1['artifact_id']}/versions/{v1['version']}"
        assert client.get(preview_url, headers=auth(OPERATOR)).status_code == 404
        base_args = {"task_id": upstream, "expected_revision": 2,
                     "version_ids": [v1["version_id"], private["version_id"]],
                     "evidence": ["Checked the saved document"]}
        bad_subset = invoke(author, "submit_result", request_id=key(), **base_args,
                            preview_version_ids=[foreign["version_id"]])
        assert bad_subset["status"] == 422
        foreign_args = {**base_args, "version_ids": [v1["version_id"], foreign["version_id"]]}
        denied = invoke(author, "submit_result", request_id=key(), **foreign_args,
                        preview_version_ids=[v1["version_id"], foreign["version_id"]])
        assert denied["status"] == 422
        lifecycle = application.state.goal_lifecycle
        original_publisher = lifecycle.operator_preview_publisher
        def fail_after_first(*args):
            publish_preview, already_shared = original_publisher(*args)
            calls = 0
            def publish_then_fail(version_id):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise ArtifactError("simulated preview failure")
                publish_preview(version_id)
            return publish_then_fail, already_shared
        lifecycle.operator_preview_publisher = fail_after_first
        try:
            failed = invoke(author, "submit_result", request_id=key(), **base_args,
                            preview_version_ids=[v1["version_id"], private["version_id"]])
        finally:
            lifecycle.operator_preview_publisher = original_publisher
        assert failed["status"] == 422
        assert client.get(preview_url, headers=auth(OPERATOR)).status_code == 404
        assert client.get(f"/v1/artifacts/{private['artifact_id']}/versions/{private['version']}",
                          headers=auth(OPERATOR)).status_code == 404
        assert use(author, "get_task", task_id=upstream)["result"]["submissions"] == []
        request_id = key()
        first = use(author, "submit_result", request_id=request_id, **base_args,
                    preview_version_ids=[v1["version_id"]])
        assert first["preview_version_ids"] == [v1["version_id"]]
        assert use(author, "submit_result", request_id=request_id, **base_args,
                   preview_version_ids=[v1["version_id"]]) == first
        conflict = invoke(author, "submit_result", request_id=request_id, **base_args,
                          preview_version_ids=[private["version_id"]])
        assert conflict["status"] == 409
        assert client.get(preview_url, headers=auth(OPERATOR)).status_code == 200
        assert client.get(f"/v1/artifacts/{private['artifact_id']}/versions/{private['version']}", headers=auth(OPERATOR)).status_code == 404
        use(reviewer, "review_result", task_id=upstream, submission_id=first["submission_id"],
            **decision("returned", revision=2))
        use(author, "update_file", workspace=True, path=path, content="Simulated fee: 19 orders.")
        v2 = publish(author, path, [lead, reviewer, downstream], artifact_id=v1["artifact_id"])
        if run_docker:
            result = use(author, "run_command", workspace=True, command="test -r proposal.md && cat proposal.md")
            assert result["exit_code"] == 0 and "19 orders" in result["stdout"]
        corrected = submit(author, upstream, 2, v2["version_id"])["result"]
        use(reviewer, "review_result", task_id=upstream, submission_id=corrected["submission_id"], **decision(revision=2))

        stale = submit(downstream, downstream_task, 1, draft["version_id"], evidence_versions={upstream: [v1["version_id"]]})
        assert stale["status"] == 409 and v2["version_id"] in stale["error"]
        verified = use(lead, "check_task_handoff", upstream_task_id=upstream, member_ids=[writer])
        assert verified["state"] == "ready" and verified["evidence_versions"] == {upstream: [v2["version_id"]]}
        assert use(downstream, "check_task_handoff", upstream_task_id=upstream)["evidence_versions"] == verified["evidence_versions"]
        assert use(downstream, "get_task", task_id=downstream_task)["result"]["submissions"] == []
        if check_with_model is not None:
            check_with_model(client, sessions[lead], upstream, writer, v2["version_id"])

        source = use(downstream, "read_artifact", workspace=True, version_id=v2["version_id"])
        assert source["content"].endswith("19 orders.")
        if run_docker:
            mounted = use(downstream, "run_command", workspace=True, artifact_version_ids=[v2["version_id"]],
                          command=f'input=/inputs/{v2["version_id"]}/artifact; '
                                  'grep -q "19 orders" "$input" && ! (printf changed > "$input")')
            assert mounted["exit_code"] == 0 and not mounted["timed_out"]
        use(downstream, "update_file", workspace=True, path="client.md", content="Use 19 orders.")
        revised = publish(downstream, "client.md", [lead], artifact_id=draft["artifact_id"])
        sent = submit(downstream, downstream_task, 1, revised["version_id"],
                      evidence_versions=verified["evidence_versions"])["result"]
        use(lead, "review_result", task_id=downstream_task, submission_id=sent["submission_id"], **decision())
        assert use(lead, "get_task", task_id=downstream_task)["status"] == "accepted"
        close = use(lead, "get_goal", goal_id=goal)["close_preview"]
        assert set(close["final_version_ids"]) == {v2["version_id"], revised["version_id"]}
        use(lead, "close_goal", goal_id=goal, request_id=key(), expected_revision=2,
            outcome="completed", confirmation=close["confirmation"])
        report = ok(client.get(f"/v1/goals/{goal}/report", headers=auth(OPERATOR)))
        assert report["status"] == "completed" and report["counts"]["accepted_tasks"] == 2


def test_fund_roles_use_actual_workspace_and_delegation_tools(tmp_path):
    exercise_strategy_handoff(tmp_path)
