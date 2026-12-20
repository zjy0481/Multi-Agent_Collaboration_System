"""Adapt model tool calls to the same delegation commands used by HTTP."""

from typing import Annotated

from pydantic import Field, ValidationError

from .collaboration import CollaborationForbidden, CollaborationInvalid, Command, ObjectId, RequestId, Text
from .delegation import TaskTerms, Version
from .delegation import CounterProposalInput, CreateProposalInput, ProposalReasonInput, ProposalVersionInput
from .task_results import ReviewResultInput, SubmitResultInput
from .teams import TeamConflict, TeamNotFound
from .workspace import ASSISTANT_DRAFT_TOOLS, WorkspaceNotFound
from .validation_feedback import validation_feedback
from .work_tools import HANDOFF_HINT, WORK_TOOLS, WorkTools


class DeliveryItem(Command):
    key: ObjectId = Field(description="Unique short name for this step, for example build or qa.")
    name: Text
    terms: TaskTerms
    depends_on: list[ObjectId] = Field(default_factory=list, max_length=32,
                                      description="Keys of earlier planned deliveries.")
    required: bool = Field(default=True, strict=True)


class PlanDelivery(Command):
    request_id: RequestId
    goal_id: ObjectId
    expected_revision: Version
    items: Annotated[list[DeliveryItem], Field(min_length=1, max_length=32)]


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
        description="Use compact output for an unfiltered overview. A goal_id or limit selects compact output automatically.")
    goal_id: ObjectId | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 50


TOOLS = {
    **WORK_TOOLS,
    "plan_delivery": (PlanDelivery, "Lead: persist the entire delivery chain in dependency order, including QA "
                      "and packaging when required. Uses normal proposal confirmations as each dependency is registered. "
                      "Set output_grants for downstream members. No duplicate create_proposal is needed."),
    "create_proposal": (CreateProposalInput, "Open an initial proposal (scope_id generated if omitted), or a revision with task_id and base_revision (no scope_id)."),
    "counter_proposal": (ProposalCounterTool, "Offer changed terms. Clears confirmations. At most three counters "
                         "per proposal. Otherwise confirm acceptable terms, reject, or withdraw your own proposal."),
    "confirm_proposal": (ProposalVersionTool, "Confirm the exact current proposal version as a required party."),
    "reject_proposal": (ProposalReasonTool, "Reject the current proposal version as a required party."),
    "withdraw_proposal": (ProposalReasonTool, "Withdraw the current proposal version you submitted."),
    "assign_task": (ProposalVersionTool, "Register one task after all required parties confirm the current initial proposal."),
    "update_task": (ProposalVersionTool, "Register a task revision after all parties confirm the current proposal and the task base still matches."),
    "get_proposal": (ReadProposalTool, "Read a proposal and the confirmations for a version you can access."),
    "get_task": (ReadTaskTool, "Read a task and its current or specified revision."),
    "check_task_handoff": (CheckTaskHandoffTool, "Preview an upstream handoff's link and input access and find jointly readable approved evidence. This does not grant access or approve work."),
    "submit_result": (SubmitResultTool, "As owner, submit exact published version IDs and evidence for the expected revision. For verification=tests use submit_with_evidence instead."),
    "review_result": (ReviewResultTool, "As the designated reviewer, decide an exact pending submission. Provide evidence per 1-based acceptance criterion; a return needs expectations and recheck items."),
    "list_delegation": (ListDelegationTool, "List visible goals, proposals and tasks. Filters select the compact view; no arguments returns the full view."),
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
        if member := self.auth.member(session_id):
            plan = getattr(self.service, "plan", None)
            available = [name for name in TOOLS if name != "plan_delivery" or (plan and plan.can_plan(member))]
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

    def execute(self, session_id, name, raw_arguments, *, on_task_result=None):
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
            if name in WORK_TOOLS:
                result = WorkTools(self.service).execute(actor, name, args, on_task_result=on_task_result)
            elif name == "get_proposal":
                result = self.service.get_proposal(actor.team_id, actor, args.proposal_id, args.version)
            elif name == "get_task":
                result = self.service.get_task(actor.team_id, actor, args.task_id, args.revision)
            elif name == "check_task_handoff":
                result = self.service.check_task_handoff(actor.team_id, actor, args.upstream_task_id,
                                                         args.member_ids, args.input_version_ids)
            elif name == "list_delegation":
                filters_supplied = bool(args.model_fields_set.intersection({"goal_id", "limit"}))
                if filters_supplied or args.compact:
                    result = self.service.compact_snapshot(actor.team_id, actor, goal_id=args.goal_id, limit=args.limit)
                else:
                    result = self.service.snapshot(actor.team_id, actor)
                    result["active_goals"] = self.service.active_goals(actor.team_id, actor)
            elif name == "plan_delivery":
                result = self.service.plan.create(actor, args)
            elif name == "create_proposal":
                if not assistant and args.task_id is None and args.scope_id is None:
                    scope = self.service.collaboration._digest([actor.id, args.goal_id, args.request_id])[:32]
                    args = args.model_copy(update={"scope_id": scope})
                result = self.service.command(actor.team_id, actor, name, args, assistant=assistant)
            elif name == "submit_result":
                body = SubmitResultInput.model_validate(args.model_dump(exclude={"task_id"}))
                result = self.service.results.command(actor.team_id, actor, args.task_id, body,
                                                      on_receipt=on_task_result)
            elif name == "review_result":
                body = ReviewResultInput.model_validate(args.model_dump(exclude={"task_id", "submission_id"}))
                result = self.service.results.command(actor.team_id, actor, args.task_id, body,
                                                      submission_id=args.submission_id, on_receipt=on_task_result)
            else:
                body = COMMAND_TYPES[name].model_validate(args.model_dump(exclude={"proposal_id"}))
                result = self.service.command(actor.team_id, actor, name, body, proposal_id=args.proposal_id,
                                              assistant=assistant, automated=True)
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
            if name in {"get_task", "get_current_work"} and isinstance(exc, TeamNotFound):
                result["next_action"] = HANDOFF_HINT
            if name == "check_task_handoff" and isinstance(exc, TeamNotFound):
                result["next_action"] = ("The task may be unavailable to you. If you have only an output grant, "
                                         "omit member_ids to check yourself; ask the dispatcher to check other members.")
            if hasattr(exc, "details"):
                result["details"] = exc.details
            return result
