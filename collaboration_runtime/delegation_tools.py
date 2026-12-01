"""Adapt model tool calls to the same delegation commands used by HTTP."""

from typing import Annotated

from pydantic import Field, ValidationError

from .collaboration import CollaborationForbidden, CollaborationInvalid, Command, ObjectId
from .delegation import CounterProposalInput, CreateProposalInput, ProposalReasonInput, ProposalVersionInput
from .task_results import ReviewResultInput, SubmitResultInput
from .teams import TeamConflict, TeamNotFound
from .workspace import ASSISTANT_DRAFT_TOOLS, WorkspaceNotFound
from .validation_feedback import validation_feedback


class ProposalCounterTool(CounterProposalInput):
    proposal_id: ObjectId


class ProposalVersionTool(ProposalVersionInput):
    proposal_id: ObjectId


class ProposalReasonTool(ProposalReasonInput):
    proposal_id: ObjectId


class ReadProposalTool(Command):
    proposal_id: ObjectId
    version: Annotated[int, Field(ge=1)] | None = None


class ReadTaskTool(Command):
    task_id: ObjectId
    revision: Annotated[int, Field(ge=1)] | None = None


class CheckTaskHandoffTool(Command):
    upstream_task_id: ObjectId
    member_ids: Annotated[list[ObjectId], Field(max_length=100)] = Field(default_factory=list,
        description="Formal member IDs of intended downstream parties; the caller is always checked too. If you only have an output grant, omit this field to check yourself; ask the dispatcher to check other members.")
    input_version_ids: Annotated[list[ObjectId], Field(max_length=100)] = Field(default_factory=list,
        description="Optional exact published input versions to check for sharing with all intended parties.")


class SubmitResultTool(SubmitResultInput):
    task_id: ObjectId


class ReviewResultTool(ReviewResultInput):
    task_id: ObjectId
    submission_id: ObjectId


class ListDelegationTool(Command):
    compact: bool | None = Field(default=None,
        description="For goal_id or limit, omit compact to infer compact output, or set compact=true.")
    goal_id: ObjectId | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 50


TOOLS = {
    "create_proposal": (CreateProposalInput, "Open an initial proposal with scope_id (no task_id or base_revision), or a revision with task_id and base_revision (no scope_id)."),
    "counter_proposal": (ProposalCounterTool, "Offer new terms for the current proposal version. This clears confirmations for the new version."),
    "confirm_proposal": (ProposalVersionTool, "Confirm the exact current proposal version as a required party."),
    "reject_proposal": (ProposalReasonTool, "Reject the current proposal version as a required party."),
    "withdraw_proposal": (ProposalReasonTool, "Withdraw the current proposal version you submitted."),
    "assign_task": (ProposalVersionTool, "Register one task after all required parties confirm the current initial proposal."),
    "update_task": (ProposalVersionTool, "Register a task revision after all parties confirm the current proposal and the task base still matches."),
    "get_proposal": (ReadProposalTool, "Read a proposal and the confirmations for a version you can access."),
    "get_task": (ReadTaskTool, "Read a task and its current or specified revision."),
    "check_task_handoff": (CheckTaskHandoffTool, "Preview an upstream handoff's link and input access and find jointly readable approved evidence. This does not grant access or approve work."),
    "submit_result": (SubmitResultTool, "As the current task owner, submit exact published version IDs and evidence for the expected revision."),
    "review_result": (ReviewResultTool, "As the designated reviewer, decide an exact pending submission. Provide evidence per 1-based acceptance criterion; a return needs expectations and recheck items."),
    "list_delegation": (ListDelegationTool, "List visible goals, proposals and tasks. For goal_id or limit, set compact=true or omit compact to infer compact output; compact=false cannot be combined with filters."),
}

COMMAND_TYPES = {
    "counter_proposal": CounterProposalInput,
    "confirm_proposal": ProposalVersionInput,
    "reject_proposal": ProposalReasonInput,
    "withdraw_proposal": ProposalReasonInput,
    "assign_task": ProposalVersionInput,
    "update_task": ProposalVersionInput,
}


class DelegationTools:
    def __init__(self, service, auth, workspace):
        self.service = service
        self.auth = auth
        self.workspace = workspace

    @staticmethod
    def handles(name):
        return name in TOOLS

    def tools_for(self, session_id):
        if self.auth.member(session_id) is not None:
            available = TOOLS.keys()
        else:
            try:
                assistant = self.workspace.actor(session_id)
            except WorkspaceNotFound:
                return []
            available = ASSISTANT_DRAFT_TOOLS.intersection(assistant.allowed_tools)
        return [
            {"type": "function", "function": {
                "name": name, "description": description, "parameters": schema.model_json_schema(),
            }} for name, (schema, description) in TOOLS.items() if name in available
        ]

    def execute(self, session_id, name, raw_arguments):
        try:
            actor = self.auth.member(session_id)
            assistant = None
            if actor is None:
                assistant = self.workspace.actor(session_id)
                if name not in ASSISTANT_DRAFT_TOOLS or name not in assistant.allowed_tools:
                    raise CollaborationForbidden("An assistant can only submit drafts in its authorized scope")
                actor = self.auth.member(assistant.parent_session_id)
                if actor is None or actor.team_id != assistant.team_id:
                    raise CollaborationForbidden("The assistant's parent member is unavailable")

            args = TOOLS[name][0].model_validate_json(raw_arguments)
            if name == "get_proposal":
                result = self.service.get_proposal(actor.team_id, actor, args.proposal_id, args.version)
            elif name == "get_task":
                result = self.service.get_task(actor.team_id, actor, args.task_id, args.revision)
            elif name == "check_task_handoff":
                result = self.service.check_task_handoff(actor.team_id, actor, args.upstream_task_id,
                                                         args.member_ids, args.input_version_ids)
            elif name == "list_delegation":
                filters_supplied = bool(args.model_fields_set.intersection({"goal_id", "limit"}))
                compact = filters_supplied if args.compact is None else args.compact
                if compact:
                    result = self.service.compact_snapshot(actor.team_id, actor, goal_id=args.goal_id, limit=args.limit)
                else:
                    if filters_supplied:
                        raise CollaborationInvalid("goal_id and limit require compact mode; set compact=true or omit compact to infer compact output")
                    result = self.service.snapshot(actor.team_id, actor)
                    result["active_goals"] = self.service.active_goals(actor.team_id, actor)
            elif name == "create_proposal":
                result = self.service.command(actor.team_id, actor, name, args, assistant=assistant)
            elif name == "submit_result":
                body = SubmitResultInput.model_validate(args.model_dump(exclude={"task_id"}))
                result = self.service.results.command(actor.team_id, actor, args.task_id, body)
            elif name == "review_result":
                body = ReviewResultInput.model_validate(args.model_dump(exclude={"task_id", "submission_id"}))
                result = self.service.results.command(actor.team_id, actor, args.task_id, body,
                                                      submission_id=args.submission_id)
            else:
                body = COMMAND_TYPES[name].model_validate(args.model_dump(exclude={"proposal_id"}))
                result = self.service.command(actor.team_id, actor, name, body, proposal_id=args.proposal_id,
                                              assistant=assistant)
            return {"ok": True, "result": result}
        except ValidationError as exc:
            return {"ok": False, "error": "Invalid delegation tool arguments", "status": 422,
                    "errors": validation_feedback(exc, TOOLS[name][0])}
        except (WorkspaceNotFound, TeamNotFound, TeamConflict, CollaborationForbidden, CollaborationInvalid) as exc:
            if isinstance(exc, TeamConflict):
                status = 409
            elif isinstance(exc, CollaborationForbidden):
                status = 403
            elif isinstance(exc, CollaborationInvalid):
                status = 422
            else:
                status = 404
            result = {"ok": False, "error": str(exc), "status": status}
            if (name == "get_proposal" or name in COMMAND_TYPES) and isinstance(exc, TeamNotFound):
                result["next_action"] = ("Use list_delegation to find proposals visible to you. Copy the full ID "
                                         "and current version from its receipt, or ask the Lead which proposal to handle.")
            if name == "get_task" and isinstance(exc, TeamNotFound):
                result["next_action"] = ("Use list_delegation to find visible tasks, or ask the Lead for an authorized output handoff. "
                                         "Repeating the same input will not help.")
            if name == "check_task_handoff" and isinstance(exc, TeamNotFound):
                result["next_action"] = ("The task may be unavailable to you. If you have only an output grant, "
                                         "omit member_ids to check yourself; ask the dispatcher to check other members.")
            if hasattr(exc, "details"):
                result["details"] = exc.details
            return result
