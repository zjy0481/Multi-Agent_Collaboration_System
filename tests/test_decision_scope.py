from collaboration_runtime.decision_scope import scope_tools


def tools(*names):
    return [{"type": "function", "function": {"name": name}} for name in names]


def names(value):
    return {t["function"]["name"] for t in value}


def test_chat_limits_private_execution_but_keeps_questions_and_coordination():
    available = tools("run_command", "create_file", "apply_patch", "ask_human", "send_message", "get_task", "plan_delivery")
    selected = scope_tools(available, purpose="message", kind="chat")
    assert names(selected) == {"ask_human", "send_message", "get_task"}
    assert all(t in available for t in selected)


def test_configured_git_actions_still_require_the_existing_group_tool_service():
    actions = {"prepare_git_branch", "create_git_commit", "request_push", "get_git_action"}
    available = tools(*actions, "get_message")
    for kind in ("chat", "assignment"):
        assert names(scope_tools(available, purpose="message", kind=kind)) == actions | {"get_message"}
        assert names(scope_tools(available, purpose="message", kind=kind, private=True)) == {"get_message"}
        assert not actions & names(scope_tools(tools("get_message"), purpose="message", kind=kind))


def test_replan_and_clarification_keep_required_authorized_actions():
    available = tools("resume_work", "plan_delivery", "ask_human", "create_proposal", "update_task", "run_command")
    assert names(scope_tools(available, purpose="task.replan")) >= {"resume_work", "plan_delivery", "ask_human", "create_proposal", "update_task"}
    assert names(scope_tools(available, purpose="clarification.resume")) >= {"ask_human", "plan_delivery", "create_proposal"}
    assert "resume_work" not in names(scope_tools(available[1:], purpose="task.replan"))


def test_stage_filter_preserves_essential_tools_and_removes_unrelated_actions():
    available = tools("run_command", "create_file", "run_validation", "review_result", "submit_result", "submit_with_evidence", "publish_artifact", "request_push", "ask_human", "plan_delivery", "resume_work", "record_lesson", "observe_lesson")
    development = names(scope_tools(available, purpose="task.assigned"))
    review = names(scope_tools(available, purpose="task.submitted"))
    coordination = names(scope_tools(available, purpose="goal.terminal"))
    replan = names(scope_tools(available, purpose="task.replan"))
    assert {"run_command", "create_file", "submit_result", "publish_artifact", "ask_human"} <= development
    assert "review_result" not in development
    assert {"run_command", "run_validation", "review_result", "ask_human"} <= review
    assert not {"submit_result", "submit_with_evidence"} & review
    assert "run_command" not in coordination and "plan_delivery" not in coordination
    assert {"resume_work", "plan_delivery", "ask_human"} <= replan
    assert not {"submit_result", "review_result", "run_command", "request_push"} & replan
    assert "plan_delivery" not in development | review
    assert not {"record_lesson", "observe_lesson"} & replan
    for purpose in ("task.needs_recheck", "clarification.resume"):
        assert {"run_command", "ask_human", "plan_delivery"} <= names(scope_tools(available, purpose=purpose))


def test_replan_defaults_to_work_and_refocus_limits_calls():
    from collaboration_runtime.decision_scope import decision_profile, decision_call_limit
    assert decision_profile({"delivery": {"purpose": "task.replan"}}) == "work"
    assert decision_profile({"delivery": {"purpose": "goal.terminal"}}) == "coordination"
    assert decision_profile({"delivery": {"purpose": "message"}}, substantive=True) == "work"
    assert decision_call_limit(refocus=True, maximum=8) == 1
    assert decision_call_limit(refocus=False, maximum=8) == 8


def test_plan_and_delegation_tools_are_not_a_second_development_session():
    allowed = tools("run_command", "create_file", "confirm_proposal", "assign_task", "prepare_delivery",
                    "update_goal_acceptance", "get_task", "plan_delivery", "read_artifact", "get_goal")
    plan = names(scope_tools(allowed, purpose="goal.plan"))
    propose = names(scope_tools(allowed, purpose="delegation.proposal"))
    assert {"get_goal", "plan_delivery", "update_goal_acceptance"} <= plan
    assert {"confirm_proposal", "assign_task", "get_task"} <= propose
    assert not {"create_file", "run_command", "prepare_delivery"} & (plan | propose)
    assert "plan_delivery" not in propose


def test_continuation_keeps_the_original_decision_scope():
    from collaboration_runtime.decision_scope import delivery_scope
    payload = {"delivery": {"purpose": "clarification.resume"}, "message": {"kind": "chat"}}
    available = tools("run_command", "ask_human", "register_goal", "create_proposal")
    for kind, expected in (("chat", {"ask_human"}), ("assignment", {"register_goal", "ask_human", "create_proposal"})):
        scope = delivery_scope({**payload, "source_message": {"kind": kind}})
        assert names(scope_tools(available, **scope)) == expected
    owner = delivery_scope({**payload, "work_purpose": "task.assigned"})
    assert "run_command" in names(scope_tools(available, **owner))


def test_private_scope_restricts_internal_tools_even_for_a_clarification():
    allowed = tools("get_message", "list_participants", "read_file", "read_artifact", "get_proposal",
                    "get_task", "ask_human", "send_message", "run_command")
    selected = names(scope_tools(allowed, purpose="clarification.resume", kind="chat", private=True))
    assert selected == {"get_message", "list_participants", "ask_human", "send_message"}
