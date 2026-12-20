"""Narrow the authorized tool list for each type of decision."""

import json

from .local_auth import OPERATOR_ID
from .progress import OWNER_DELIVERIES
from .telemetry import request_profile


PRIVATE_TOOLS = {"get_message", "list_participants", "ask_human", "send_message"}
GIT_ACTIONS = {"prepare_git_branch", "create_git_commit", "request_push", "get_git_action"}
STATUS = PRIVATE_TOOLS | {"get_goal", "get_task", "list_delegation", "get_proposal", "check_task_handoff"}
NEGOTIATE = {"create_proposal", "counter_proposal", "confirm_proposal", "reject_proposal",
             "withdraw_proposal", "assign_task", "update_task"}
PLAN = STATUS | NEGOTIATE | {"plan_delivery", "update_goal_acceptance", "list_artifacts",
                            "read_artifact", "list_workspace_readers"}
PROJECT_TOOLS = {"retrieve_lessons", "read_lesson", "publish_project_lesson"}


def delivery_scope(payload):
    """Carry the originating stage through answers, including old persisted deliveries."""
    purpose = payload.get("work_purpose", payload["delivery"]["purpose"])
    source = payload["message"]
    if purpose in {"clarification.resume", "clarification.correction", "message.correction", "git.result"}:
        source = payload.get("source_message") or source
        if source.get("kind") in {"chat", "nudge", "progress", "assignment"}:
            purpose = "message"
    if payload.get("assignment_observer"):
        purpose = "observer"
    return {"purpose": purpose, "kind": source.get("kind"), "private": bool(payload.get("private_chat"))}


def is_conversation(scope):
    return scope["private"] or (scope["purpose"] == "message" and scope["kind"] in {"chat", "nudge", "progress"})


def decision_step_limit(window, scope):
    """Bound one-off requests. Formal work uses renewable checkpoint windows."""
    return min(window * 5, 4) if scope and is_conversation(scope) else window * 5


def scope_tools(tools, *, purpose, kind=None, private=False, refocus=False):
    """Every selection is an intersection. The tool services still authorize every action."""
    include, exclude = None, set()
    if private:
        include = PRIVATE_TOOLS
    elif purpose == "observer":
        include = STATUS
    elif purpose == "message" and kind in {"chat", "nudge", "progress"}:
        include = STATUS | GIT_ACTIONS | {"list_artifacts", "get_current_work"}
    elif purpose == "goal.terminal":
        include = {"get_goal", "activate_goal", "list_delegation"}
    elif purpose == "message" and kind == "assignment":
        # The Lead can share a draft or propose a push on a configured target.
        # Neither action opens a second implementation session.
        include = PLAN | GIT_ACTIONS | PROJECT_TOOLS | {"register_goal", "publish_artifact"}
    elif purpose in {"goal.plan", "goal.active"}:
        include = PLAN | PROJECT_TOOLS
    elif purpose == "delegation.proposal":
        include = PLAN - {"plan_delivery"}
    elif purpose == "task.replan":
        include = PLAN | PROJECT_TOOLS | {"resume_work", "get_current_work"}
    elif purpose in {"goal.close_ready", "task.approved"}:
        include = PLAN | PROJECT_TOOLS | {"close_goal", "get_current_work"}
    elif purpose in OWNER_DELIVERIES or purpose == "task.submitted":
        exclude = NEGOTIATE | {"plan_delivery", "update_goal_acceptance", "activate_goal", "close_goal"}
        if purpose == "task.submitted":
            exclude.update({"submit_result", "submit_with_evidence", "prepare_delivery",
                            "publish_artifact", "create_git_commit", "prepare_git_branch", "request_push"})
        else:
            exclude.add("review_result")
        if refocus:
            exclude.update(PROJECT_TOOLS)
            exclude.update({"record_lesson", "retrieve_lessons", "read_lesson", "read_handoff",
                            "handoff_lessons", "record_lesson_use", "observe_lesson", "get_experience",
                            "create_fork", "send_fork_message", "decide_fork_result"})
    return [tool for tool in tools if (name := tool["function"]["name"]) not in exclude
            and (include is None or name in include)]


def private_call_allowed(call, work):
    """Private replies cannot launch workspace work or forward a conversation."""
    name = call["function"]["name"]
    if name in {"send_message", "submit_result", "submit_with_evidence", "review_result"}:
        try:
            args = json.loads(call["function"]["arguments"])
        except (TypeError, ValueError):
            return False
        if not isinstance(args, dict):
            return False
        if name == "send_message":
            return args.get("recipient_id") == OPERATOR_ID
        # Preserve the existing direct confirmation path on a known formal
        # task. Its service checks the live party, versions, evidence and ACL.
        return any(item["task_id"] == args.get("task_id") and
                   item["revision"] == args.get("expected_revision") for item in work)
    return name in PRIVATE_TOOLS


def tool_restriction(call, scope, payload, *, refocus):
    """Apply the same stage boundary at dispatch, even after restoring a tool checkpoint."""
    if scope["private"]:
        work = () if scope["kind"] == "nudge" else payload.get("visible_work", ())
        if not private_call_allowed(call, work):
            return "Private conversation only. Reply directly here to local-operator."
    elif not scope_tools([call], refocus=refocus, **scope):
        return "This tool is not available for this delivery. Use only tools listed for the current stage."
    return None


def decision_profile(payload, *, substantive=False):
    return "work" if substantive else request_profile(payload)


def decision_call_limit(*, refocus, maximum):
    return min(1, maximum) if refocus else maximum
