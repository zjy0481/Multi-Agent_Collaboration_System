"""Versioned negotiation and task registration in the collaboration transaction."""

import json
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from .artifacts import ArtifactNotFound
from .collaboration import (
    CollaborationForbidden, CollaborationInvalid, Command, ObjectId, RequestId, Text, _now,
)
from .local_auth import Principal
from .delivery_plan import DeliveryPlan
from .task_results import TaskResults
from .workflow import task_execution
from .teams import TeamConflict, TeamNotFound


Version = Annotated[int, Field(ge=1, strict=True)]
Members = Annotated[list[ObjectId], Field(max_length=100)]
TermsList = Annotated[list[Text], Field(min_length=1, max_length=32)]


class TaskTerms(Command):
    deliverables: TermsList
    acceptance_criteria: TermsList
    owner_id: ObjectId
    reviewer_id: ObjectId
    commitment_ids: Members = Field(default_factory=list)
    input_version_ids: Members = Field(default_factory=list)
    dependency_ids: Members = Field(default_factory=list)
    verification: Literal["tests"] | None = Field(default=None, description=(
        "Use tests for formal QA. Submission then requires nonempty host-verified assertions "
        "on the exact approved inputs cited from each dependency."))
    parent_task_id: ObjectId | None = None
    output_grants: dict[ObjectId, TermsList] = Field(default_factory=dict, max_length=100,
        description=('Map each formal team member_id to a list of workspace-relative output paths, for example '
                     '{"member-id": ["reports/result.md"]}. Do not use paths as keys. Get member IDs from list_participants. '
                     'Do not include the local operator or session IDs: the operator receives completed final '
                     'artifacts through the goal delivery. Existing artifact ACLs still apply.'),
        examples=[{"member-id": ["reports/result.md"]}])

    def normalized(self):
        terms = self.model_dump()
        if self.verification is None:
            terms.pop("verification")
        for field in ("commitment_ids", "input_version_ids", "dependency_ids"):
            terms[field] = sorted(set(terms[field]))
        if self.output_grants:
            terms["output_grants"] = {member: sorted(set(paths)) for member, paths in self.output_grants.items()}
        else:
            terms.pop("output_grants")
        return terms


class CreateProposalInput(Command):
    request_id: RequestId
    goal_id: ObjectId
    scope_id: ObjectId | None = None
    task_id: ObjectId | None = None
    base_revision: Version | None = None
    terms: TaskTerms


class ProposalVersionInput(Command):
    request_id: RequestId
    expected_version: Version


class CounterProposalInput(ProposalVersionInput):
    base_revision: Version | None = None
    terms: TaskTerms


class ProposalReasonInput(ProposalVersionInput):
    reason: Text


class DelegationConflict(TeamConflict):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}


DRAFT_OPERATIONS = {"create_proposal", "counter_proposal"}
REGISTRATION_OPERATIONS = {"assign_task", "update_task"}
MAX_AUTOMATED_COUNTERS = 3


class DelegationService:
    def __init__(self, collaboration, workspace):
        self.collaboration = collaboration
        self.db = collaboration.db
        self.artifacts = workspace.artifacts
        self.forks = None
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS assignment_required_inputs (
                message_id TEXT NOT NULL REFERENCES team_messages(id),
                owner_id TEXT NOT NULL,
                version_id TEXT NOT NULL,
                PRIMARY KEY (message_id, owner_id, version_id)
            );
            CREATE TABLE IF NOT EXISTS delegation_tasks (
                id TEXT PRIMARY KEY,
                team_id TEXT NOT NULL REFERENCES teams(team_id),
                goal_id TEXT NOT NULL REFERENCES team_goals(id),
                revision INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS delegation_tasks_team ON delegation_tasks(team_id);
            CREATE TABLE IF NOT EXISTS delegation_revisions (
                task_id TEXT NOT NULL REFERENCES delegation_tasks(id),
                revision INTEGER NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY (task_id, revision)
            );
            CREATE TABLE IF NOT EXISTS delegation_proposals (
                id TEXT PRIMARY KEY,
                team_id TEXT NOT NULL REFERENCES teams(team_id),
                goal_id TEXT NOT NULL REFERENCES team_goals(id),
                scope_id TEXT,
                task_id TEXT REFERENCES delegation_tasks(id),
                current_version INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS delegation_proposals_team ON delegation_proposals(team_id);
            CREATE UNIQUE INDEX IF NOT EXISTS delegation_initial_scope
                ON delegation_proposals(goal_id, scope_id) WHERE task_id IS NULL;
            CREATE TABLE IF NOT EXISTS delegation_versions (
                proposal_id TEXT NOT NULL REFERENCES delegation_proposals(id),
                version INTEGER NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY (proposal_id, version)
            );
            CREATE TABLE IF NOT EXISTS delegation_events (
                seq INTEGER PRIMARY KEY REFERENCES collaboration_events(seq),
                data TEXT NOT NULL,
                occurred_at TEXT
            );
            CREATE TABLE IF NOT EXISTS delegation_notifications (
                message_id TEXT PRIMARY KEY REFERENCES team_messages(id),
                event_id INTEGER NOT NULL REFERENCES delegation_events(seq)
            );
        """)
        if "occurred_at" not in {row["name"] for row in self.db.execute("PRAGMA table_info(delegation_events)")}:
            self.db.execute("ALTER TABLE delegation_events ADD COLUMN occurred_at TEXT")
        self.results = TaskResults(self)
        self.plan = DeliveryPlan(self)

    def proposal_team(self, proposal_id):
        row = self.db.execute("SELECT team_id FROM delegation_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if row is None:
            raise TeamNotFound("Proposal not found")
        return row["team_id"]

    def _goal(self, team_id, actor, goal_id, *, active=False):
        row = self.db.execute(
            "SELECT * FROM team_goals WHERE team_id = ? AND id = ?", (team_id, goal_id),
        ).fetchone()
        if row is None:
            raise TeamNotFound("Goal not found")
        source = self.collaboration._message_for(team_id, actor, row["source_message_id"])
        if active and row["status"] != "active":
            raise DelegationConflict("Goal is no longer active")
        return row, source

    def _can_read(self, team_id, actor, record):
        if actor.id not in record["readers"]:
            return False
        try:
            self.collaboration._message_for(team_id, actor, record["source_message_id"])
            return all(
                actor.session_id in self.artifacts.reference_readers(team_id, version)
                for version in record["terms"]["input_version_ids"]
            )
        except (TeamNotFound, ArtifactNotFound):
            return False

    @staticmethod
    def _view(record):
        return {key: value for key, value in record.items()
                if key not in {"readers", "registration", "confirmation_events", "result_reference"}}

    def _proposal(self, team_id, proposal_id, version=None):
        row = self.db.execute("""
            SELECT v.data FROM delegation_proposals p JOIN delegation_versions v ON v.proposal_id = p.id
            WHERE p.team_id = ? AND p.id = ? AND v.version = COALESCE(?, p.current_version)
        """, (team_id, proposal_id, version)).fetchone()
        if row is None:
            raise TeamNotFound("Proposal not found")
        return json.loads(row["data"])

    def _task(self, team_id, task_id, revision=None):
        row = self.db.execute("""
            SELECT r.data FROM delegation_tasks t JOIN delegation_revisions r ON r.task_id = t.id
            WHERE t.team_id = ? AND t.id = ? AND r.revision = COALESCE(?, t.revision)
        """, (team_id, task_id, revision)).fetchone()
        if row is None:
            raise TeamNotFound("Task not found")
        return json.loads(row["data"])

    def _visible_proposal(self, team_id, actor, proposal_id, version=None):
        record = self._proposal(team_id, proposal_id, version)
        if not self._can_read(team_id, actor, record):
            raise TeamNotFound("Proposal not found")
        return record

    def _visible_task(self, team_id, actor, task_id, revision=None):
        record = self._task(team_id, task_id, revision)
        if not self._can_read(team_id, actor, record):
            raise TeamNotFound("Task not found")
        return record

    def get_proposal(self, team_id, actor, proposal_id, version=None):
        self.collaboration.team(team_id, actor)
        return self._view(self._visible_proposal(team_id, actor, proposal_id, version))

    def get_task(self, team_id, actor, task_id, revision=None):
        self.collaboration.team(team_id, actor)
        task = self._visible_task(team_id, actor, task_id, revision)
        result = {**self._view(task), **self.results.view(actor, task, revision)}
        if actor.id == self.collaboration.teams.get(team_id)["lead_member_id"]:
            if execution := task_execution(self.db, task):
                result["execution"] = execution
        return result

    def check_task_handoff(self, team_id, actor, upstream_task_id, member_ids, input_version_ids):
        """Preview link and artifact access without granting access or approving a result."""
        team = self.collaboration.team(team_id, actor)
        task = self._task(team_id, upstream_task_id)
        full_access = self._can_read(team_id, actor, task)
        grants = task["terms"].get("output_grants", {})
        if not full_access and actor.id not in grants:
            raise TeamNotFound("Task not found")
        try:
            self._goal(team_id, actor, task["goal_id"])
        except TeamNotFound:
            raise TeamNotFound("Task not found") from None
        requested = set(member_ids) | {actor.id}
        if not full_access and requested != {actor.id}:
            raise TeamNotFound("Task not found")
        roster = {m["member_id"]: Principal(m["member_id"], team_id, m["session_id"])
                  for m in team["members"]}
        if not requested <= roster.keys():
            raise CollaborationInvalid("Members must identify formal team members")
        participants = [roster[mid] for mid in sorted(requested)]
        missing_goal = []
        for member in participants:
            try:
                self.collaboration._message_for(team_id, member, task["source_message_id"])
            except TeamNotFound:
                missing_goal.append(member.id)
        missing_link = [member.id for member in participants
                        if not self._can_link_dependency(team_id, member, task)]
        missing_input = {member.id: [] for member in participants}
        for version_id in sorted(set(input_version_ids)):
            try:
                readers = self.artifacts.reference_readers(team_id, version_id)
            except ArtifactNotFound:
                raise TeamNotFound("Input version not found") from None
            if actor.session_id not in readers:
                raise TeamNotFound("Input version not found")
            for member in participants:
                if member.session_id not in readers:
                    missing_input[member.id].append(version_id)
        missing_input = {mid: ids for mid, ids in missing_input.items() if ids}
        fact = self.results.current_acceptance_fact(team_id, task["goal_id"], upstream_task_id)
        result = {"missing_goal_access": missing_goal, "missing_link_access": missing_link,
                  "missing_input_access": missing_input}
        if missing_goal:
            result.update(state="needs_access", guidance="Use only members who can read the goal's source assignment.")
        elif missing_link or missing_input:
            result.update(state="needs_access", guidance="Ask the dispatcher to arrange task access or output grants and the publisher to share each input with the listed members, then check again.")
        elif not fact:
            result.update(state="waiting_approval", guidance="The upstream result needs current approval before it can be used as approved evidence.")
        else:
            visible_sets, missing_approved_outputs = [], []
            for member in participants:
                visible = self.results.visible_outputs(task, member, fact["versions"])
                visible_sets.append({version["version_id"] for version in visible})
                if not self.results.complete_handoff(grants.get(member.id), fact["versions"], visible):
                    missing_approved_outputs.append(member.id)
            result["missing_approved_output_member_ids"] = missing_approved_outputs
            jointly_visible = sorted(set.intersection(*visible_sets))
            if not jointly_visible:
                result.update(
                    state="needs_access",
                    guidance=(
                        "Ask the dispatcher and publisher to arrange matching output grants and artifact "
                        "access for all intended parties. Compare exact output_grants file paths with "
                        "approved source_path values; artifacts are published as files, so a directory or "
                        "archive base name cannot substitute. Ask the Lead to revise a wrong or unpublishable "
                        "grant through the formal task-revision workflow, or ask the publisher to share a "
                        "new version when reader access is missing. The platform will not add readers "
                        "automatically."
                    ),
                )
            else:
                result.update(state="ready", evidence_versions={upstream_task_id: jointly_visible},
                              guidance="Use the approved versions that support your result in evidence_versions.")
                if missing_approved_outputs:
                    result["guidance"] += (
                        " Before adding dependency_ids, confirm that the dependent owner can receive all "
                        "required outputs. Compare exact output_grants file paths with approved source_path "
                        "values; a directory or archive base name is not a published file. Ask the Lead to "
                        "revise a wrong or unpublishable grant through the formal task-revision workflow, or "
                        "ask the publisher to share a new version when reader access is missing."
                    )
        return result

    def snapshot(self, team_id, actor):
        self.collaboration.team(team_id, actor)
        result = {}
        for key, table, load in (
            ("proposals", "delegation_proposals", self._proposal),
            ("tasks", "delegation_tasks", self._task),
        ):
            records = (load(team_id, row["id"]) for row in self.db.execute(
                f"SELECT id FROM {table} WHERE team_id = ? ORDER BY rowid", (team_id,),
            ))
            result[key] = [self._view(record) for record in records if self._can_read(team_id, actor, record)]
            if key == "tasks":
                for task in result[key]:
                    task["status"] = self.results.status(task)
        return result

    def compact_snapshot(self, team_id, actor, goal_id=None, limit=50):
        """Return a bounded, ACL-filtered overview of current delegation state."""
        self.collaboration.team(team_id, actor)
        if goal_id is not None:
            self._goal(team_id, actor, goal_id)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise CollaborationInvalid("Limit must be between 1 and 100")
        goals = self.active_goals(team_id, actor)
        result = {"active_goals": [{field: goal[field] for field in ("id", "status", "revision")}
                                   for goal in goals if goal_id is None or goal["id"] == goal_id],
                  "proposals": [], "tasks": [], "truncated": {}}
        for key, table, versions, id_column, current in (
            ("proposals", "delegation_proposals", "delegation_versions", "proposal_id", "current_version"),
            ("tasks", "delegation_tasks", "delegation_revisions", "task_id", "revision"),
        ):
            version_column = "version" if key == "proposals" else "revision"
            query = (f"SELECT v.data FROM {table} p JOIN {versions} v "
                     f"ON v.{id_column} = p.id AND v.{version_column} = p.{current} "
                     "WHERE p.team_id = ?")
            params = [team_id]
            if goal_id is not None:
                query += " AND p.goal_id = ?"
                params.append(goal_id)
            query += " ORDER BY p.rowid DESC"
            result["truncated"][key] = False
            for row in self.db.execute(query, params):
                record = json.loads(row["data"])
                if not self._can_read(team_id, actor, record):
                    continue
                if len(result[key]) == limit:
                    result["truncated"][key] = True
                    break
                if key == "proposals":
                    item = {field: record[field] for field in
                            ("id", "goal_id", "task_id", "scope_id", "version", "status")}
                    item["pending_member_ids"] = (sorted(set(record["required_member_ids"]) -
                                                          set(record["confirmation_ids"]))
                                                  if record["status"] == "open" else [])
                else:
                    item = {field: record[field] for field in ("id", "goal_id", "revision")}
                    item.update(status=self.results.status(record),
                                owner_id=record["terms"]["owner_id"],
                                reviewer_id=record["terms"]["reviewer_id"])
                    if actor.id == self.collaboration.teams.get(team_id)["lead_member_id"]:
                        if execution := task_execution(self.db, record):
                            item["execution"] = execution
                result[key].append(item)
        return result

    def active_goals(self, team_id, actor):
        self.collaboration.team(team_id, actor)
        goals = []
        for row in self.db.execute("SELECT id FROM team_goals WHERE team_id = ? AND status = 'active'", (team_id,)):
            try:
                goal, _ = self._goal(team_id, actor, row["id"])
            except TeamNotFound:
                continue
            goals.append(dict(goal))
        return goals

    def _event_record(self, team_id, seq):
        row = self.db.execute("""
            SELECT e.type, d.data FROM delegation_events d JOIN collaboration_events e ON e.seq = d.seq
            WHERE e.team_id = ? AND d.seq = ?
        """, (team_id, seq)).fetchone()
        return (row["type"], json.loads(row["data"])) if row else (None, None)

    def event(self, team_id, actor, event_type, seq):
        if not event_type.startswith(("proposal.", "task.")):
            return None
        actual, record = self._event_record(team_id, seq)
        if actual != event_type or not self._can_read(team_id, actor, record):
            return None
        key = "proposal" if event_type.startswith("proposal.") else "task"
        return {key: self._view(record), **self.results.event_reference(actor, record)}

    def proposal_context(self, actor, record):
        version = self._visible_proposal(actor.team_id, actor, record["id"], record["version"])
        context = {"proposal": self._view(version)}
        action = self._proposal_action(version, actor.id)
        if action and self._proposal(actor.team_id, record["id"])["version"] == version["version"]:
            context["proposal_action"] = action
        return context

    def execution_context(self, message_id, actor):
        row = self.db.execute(
            "SELECT event_id FROM delegation_notifications WHERE message_id = ?", (message_id,),
        ).fetchone()
        if row is None:
            return None
        event_type, record = self._event_record(actor.team_id, row["event_id"])
        if record is None or not self._can_read(actor.team_id, actor, record):
            return None
        if event_type.startswith("proposal."):
            return self.proposal_context(actor, record)
        context = {"task": self._view(record), **self.results.event_reference(actor, record)}
        if event_type == "task.needs_recheck":
            current = self._task(actor.team_id, record["id"])
            if current["revision"] == record["revision"]:
                context["recheck"] = self.results.recheck_context(current, actor)
        if event_type in {"task.assigned", "task.ready", "task.updated", "task.returned"}:
            context.update(self.results.dependency_handoff(record, actor))
        if event_type == "task.approved" and self.collaboration.goal_lifecycle is not None:
            team = self.collaboration.teams.get(actor.team_id)
            if actor.id == team["lead_member_id"]:
                goal = self.collaboration.goal_lifecycle.get_goal(actor.team_id, actor, record["goal_id"])
                if goal.get("close_preview", {}).get("confirmation"):
                    context["goal_close_ready"] = True
        if event_type == "task.submitted" and actor.id == record["terms"]["reviewer_id"]:
            reference = context.get("result_reference")
            current = self._task(actor.team_id, record["id"])
            if reference is not None and current["revision"] == record["revision"]:
                submission = self.results._latest(record["id"], record["revision"])
                if submission is not None and submission["id"] == reference["submission_id"] and submission["review"] is None:
                    context["review_request"] = {
                        "submission": submission,
                        "packet": self.results.review_packet(actor, record, submission),
                        "instruction": "Read the submitted versions and review every acceptance criterion. "
                                       "Call review_result with the task ID, submission ID, task revision, "
                                       "and one evidence-backed finding per criterion.",
                    }
        if event_type == "task.returned":
            reference = context.get("result_reference")
            current = self._task(actor.team_id, record["id"])
            if reference is not None and current["revision"] == record["revision"]:
                submission = self.results._latest(record["id"], record["revision"])
                review = submission["review"] if submission and submission["id"] == reference["submission_id"] else None
                if review and review["id"] == reference.get("review_id") and review["decision"] == "returned":
                    context["current_return"] = True
        return context

    def _emit(self, team_id, event_type, record):
        seq = self.collaboration._event(team_id, event_type, record["id"])
        self.db.execute("INSERT INTO delegation_events(seq, data, occurred_at) VALUES (?, ?, ?)",
                        (seq, json.dumps(record), _now()))
        return seq

    def _notify(self, team_id, actor, event_id, *, recipient, targets, text, mentions, purpose, completed_targets=()):
        message = self.collaboration._create_message(
            team_id, actor, recipient=recipient, text=text, kind="progress", mentions=mentions, reply_to=None,
        )
        targets = tuple(targets)
        completed = set(completed_targets)
        self.collaboration._deliver(message, (target for target in targets if target not in completed), purpose)
        self.collaboration._deliver(message, (target for target in targets if target in completed), purpose,
                                    status="completed")
        self.db.execute("INSERT INTO delegation_notifications VALUES (?, ?)", (message["message_id"], event_id))
        return message["message_id"]

    @staticmethod
    def _parties(dispatcher, terms):
        return {dispatcher, terms["owner_id"], terms["reviewer_id"], *terms["commitment_ids"]}

    def _validate_terms(self, team_id, actor, members, record):
        required = set(record["required_member_ids"])
        terms = record["terms"]
        if not terms.get("output_grants", {}).keys() <= members.keys():
            raise CollaborationInvalid(
                'Output grants must identify formal team members. Use member_id keys and lists of workspace-relative '
                'output paths as values, for example {"member-id": ["reports/result.md"]}. '
                'Use list_participants to find formal member IDs in the roster; do not use session IDs or local-operator. '
                'The operator receives completed final artifacts through the goal delivery. Remove invalid keys '
                'or replace them with formal member IDs, then resubmit the proposal.'
            )
        if not required <= members.keys():
            raise CollaborationInvalid("Commitments must identify formal team members")
        self.plan.validate_contract(record)
        participants = [members[member_id] for member_id in sorted(required | {actor.id})]
        for member in participants:
            try:
                self.collaboration._message_for(team_id, member, record["source_message_id"])
            except TeamNotFound as exc:
                raise CollaborationForbidden("A commitment party cannot read the goal source") from exc
        declared = set(record.get("required_input_version_ids", []))
        declared.update(row["version_id"] for row in self.db.execute(
            "SELECT version_id FROM assignment_required_inputs WHERE message_id = ? AND owner_id = ?",
            (record["source_message_id"], terms["owner_id"])))
        share_input = ("Ask an authorized publisher to use publish_artifact with reader_session_ids for all "
                       "commitment parties, then use the returned version_id in input_version_ids.")
        for version_id in sorted(set(terms["input_version_ids"]) | declared):
            try:
                readers = self.artifacts.reference_readers(team_id, version_id)
            except ArtifactNotFound:
                readers = set()
            if actor.session_id not in readers:
                raise TeamNotFound(f"Input version not found. Check the ID with list_artifacts. {share_input}")
            if any(member.session_id not in readers for member in participants):
                raise CollaborationForbidden(f"An input version is not shared with every commitment party. {share_input}")
        missing = sorted(declared - set(terms["input_version_ids"]))
        if missing:
            raise CollaborationInvalid("Missing required input version IDs: " + ", ".join(missing))
        self._validate_links(team_id, participants, record)

    @staticmethod
    def _check_assistant_scope(assistant, task_id, scope_id):
        if assistant.scope_id != (task_id or scope_id):
            raise CollaborationForbidden("Assistant is outside the authorized negotiation scope")

    def _check_assistant_draft(self, assistant, record):
        self._check_assistant_scope(assistant, record["task_id"], record["scope_id"])
        if not set(record["terms"]["input_version_ids"]) <= set(assistant.versions):
            raise CollaborationForbidden("Input version was not handed off to this assistant")
        if self.forks is not None and self.forks.exists(assistant.session_id):
            fork = self.forks.require_active(assistant.session_id)
            if record["goal_id"] != fork["goal_id"] or record["base_revision"] != fork["expected_revision"]:
                raise CollaborationForbidden("The draft is outside the assistant's goal or task revision")
            allowed_sessions = {fork["parent_session_id"], *fork["contact_session_ids"]}
            team = self.collaboration.teams.get(assistant.team_id)
            allowed_members = {member["member_id"] for member in team["members"]
                               if member["session_id"] in allowed_sessions}
            intended = self._parties(record["dispatcher_id"], record["terms"]) | set(record["terms"].get("output_grants", {}))
            if not intended <= allowed_members:
                raise CollaborationForbidden("Draft commitments include a party outside the assistant grant")

    def _can_link_dependency(self, team_id, member, target):
        return member.id in target["terms"].get("output_grants", {}) or self._can_read(team_id, member, target)

    def _validate_links(self, team_id, participants, record):
        invisible_link = ("Linked task not found. Check the ID with list_delegation. Every commitment party "
                          "needs task access or, for a dependency, an explicit output grant. "
                          "Ask the dispatcher to coordinate the handoff or use check_task_handoff if authorized.")
        for field in ("parent_task_id", "dependency_ids"):
            pending = list(self._links(record["terms"], field))
            for task_id in pending:
                try:
                    target = self._task(team_id, task_id)
                except TeamNotFound:
                    raise TeamNotFound(invisible_link) from None
                if any(not (self._can_link_dependency(team_id, member, target) if field == "dependency_ids"
                            else self._can_read(team_id, member, target)) for member in participants):
                    raise TeamNotFound(invisible_link)
                if target["goal_id"] != record["goal_id"]:
                    raise CollaborationInvalid("Task links must stay within the same goal")
            visited = set()
            while pending:
                task_id = pending.pop()
                if task_id == record["task_id"]:
                    raise CollaborationInvalid(f"{field} would create a task cycle")
                if task_id in visited:
                    continue
                visited.add(task_id)
                pending.extend(self._links(self._task(team_id, task_id)["terms"], field))

    @staticmethod
    def _links(terms, field):
        value = terms[field]
        if field == "dependency_ids":
            return value
        return [value] if value is not None else []

    def _check_basis(self, team_id, actor, task_id, expected, *, show_changes=True):
        if task_id is None:
            return None
        current = self._task(team_id, task_id)
        if current["revision"] == expected:
            return current
        base = self._task(team_id, task_id, expected) if show_changes and expected < current["revision"] else None
        changes = {}
        if base and self._can_read(team_id, actor, base) and self._can_read(team_id, actor, current):
            changes = {
                key: {"before": base["terms"].get(key), "after": current["terms"].get(key)}
                for key in base["terms"].keys() | current["terms"].keys()
                if base["terms"].get(key) != current["terms"].get(key)
            }
        raise DelegationConflict("Task base revision changed", {
            "expected_revision": expected, "current_revision": current["revision"], "changes": changes,
        })

    def _save_version(self, record, *, new=False):
        encoded = json.dumps(record)
        if new:
            self.db.execute(
                "INSERT INTO delegation_versions VALUES (?, ?, ?)", (record["id"], record["version"], encoded),
            )
        else:
            self.db.execute(
                "UPDATE delegation_versions SET data = ? WHERE proposal_id = ? AND version = ?",
                (encoded, record["id"], record["version"]),
            )

    def _new_version(self, team_id, actor, lead, members, previous, terms, *, base_revision, assistant):
        if assistant is not None:
            self._check_assistant_draft(assistant, {**previous, "terms": terms, "base_revision": base_revision})
        base = self._check_basis(team_id, actor, previous["task_id"], base_revision, show_changes=assistant is None)
        required = self._parties(previous["dispatcher_id"], terms)
        if "terms" in previous:
            required.update(self._parties(previous["dispatcher_id"], previous["terms"]))
        if base is not None:
            required.update(self._parties(base["dispatcher_id"], base["terms"]))
        record = {
            **previous, "terms": terms, "base_revision": base_revision, "status": "open",
            "required_member_ids": sorted(required), "readers": sorted(required | {lead, actor.id}),
            "confirmation_ids": [], "confirmation_events": {}, "proposer_id": actor.id,
            "assistant_session_id": assistant.session_id if assistant is not None else None,
            "created_at": _now(),
        }
        self._validate_terms(team_id, actor, members, record)
        return record

    def _create(self, team_id, actor, lead, members, body, terms, assistant):
        if assistant is not None:
            self._check_assistant_scope(assistant, body.task_id, body.scope_id)
        goal, _ = self._goal(team_id, actor, body.goal_id, active=True)
        if body.task_id is not None:
            if body.base_revision is None or body.scope_id is not None:
                raise CollaborationInvalid("A task revision requires a base revision and uses the task scope")
            old = self._visible_task(team_id, actor, body.task_id)
            if old["goal_id"] != body.goal_id:
                raise CollaborationInvalid("Task belongs to another goal")
            dispatcher = old["dispatcher_id"]
        else:
            if body.scope_id is None or body.base_revision is not None:
                raise CollaborationInvalid("An initial proposal requires a negotiation scope")
            present = self.db.execute("""
                SELECT id FROM delegation_proposals WHERE goal_id = ? AND scope_id = ? AND task_id IS NULL
            """, (body.goal_id, body.scope_id)).fetchone()
            if present:
                existing = self._visible_proposal(team_id, actor, present["id"])
                details = None
                if assistant is None:
                    details = {
                        "proposal_id": existing["id"],
                        "current_version": existing["version"],
                        "proposal_status": existing["status"],
                    }
                raise DelegationConflict("Negotiation scope already has a proposal", details)
            dispatcher = actor.id
        record = self._new_version(team_id, actor, lead, members, {
            "id": uuid4().hex, "team_id": team_id, "version": 1, "goal_id": body.goal_id, "task_id": body.task_id,
            "scope_id": body.scope_id, "dispatcher_id": dispatcher, "source_message_id": goal["source_message_id"],
        }, terms, base_revision=body.base_revision, assistant=assistant)
        self.db.execute("INSERT INTO delegation_proposals VALUES (?, ?, ?, ?, ?, 1)",
                        (record["id"], team_id, body.goal_id, body.scope_id, body.task_id))
        self._save_version(record, new=True)
        event_id = self._emit(team_id, "proposal.created", record)
        self._notify_proposal(team_id, actor, members, event_id, record, record["required_member_ids"])
        return self._proposal_receipt(record, event_id)

    def _counter(self, team_id, actor, lead, members, record, body, terms, assistant):
        if record["task_id"] is None and body.base_revision is not None:
            raise CollaborationInvalid("An initial proposal has no base revision")
        base_revision = body.base_revision if body.base_revision is not None else record["base_revision"]
        revised = self._new_version(team_id, actor, lead, members, {**record, "version": record["version"] + 1},
                                    terms, base_revision=base_revision, assistant=assistant)
        record["status"] = "superseded"
        self._save_version(record)
        self._save_version(revised, new=True)
        self.db.execute("UPDATE delegation_proposals SET current_version = ? WHERE id = ?",
                        (revised["version"], revised["id"]))
        event_id = self._emit(team_id, "proposal.countered", revised)
        self._notify_proposal(team_id, actor, members, event_id, revised, revised["required_member_ids"])
        return self._proposal_receipt(revised, event_id)

    @staticmethod
    def _proposal_action(record, actor_id):
        if (record["status"] == "open" and record["proposer_id"] == actor_id
                and set(record["required_member_ids"]) <= set(record["confirmation_ids"])):
            return "assign_task" if record["task_id"] is None else "update_task"
        return None

    @staticmethod
    def _proposal_receipt(record, event_id, *, actor_id=None):
        pending = set(record["required_member_ids"]) - set(record["confirmation_ids"])
        receipt = {"proposal_id": record["id"], "version": record["version"], "status": record["status"],
                   "pending_member_ids": sorted(pending), "event_id": event_id}
        if actor_id is not None:
            action = DelegationService._proposal_action(record, actor_id)
            if action:
                receipt["proposal_action"] = action
        return receipt

    def _notify_proposal(self, team_id, actor, members, event_id, record, recipient_ids):
        for member_id in sorted(set(recipient_ids) - {actor.id}):
            member = members[member_id]
            if self._can_read(team_id, member, record):
                self._notify(team_id, actor, event_id, recipient=member.id, targets=[member.session_id],
                             text="委托草案有更新", mentions=[], purpose="delegation.proposal")

    def _confirm(self, team_id, actor, members, record):
        if actor.id not in record["required_member_ids"]:
            raise CollaborationForbidden("Only a commitment party can confirm this version")
        self._check_basis(team_id, actor, record["task_id"], record["base_revision"])
        existing = record["confirmation_events"].get(actor.id)
        if existing is not None:
            return self._proposal_receipt(record, existing, actor_id=actor.id)
        record["confirmation_ids"] = sorted({*record["confirmation_ids"], actor.id})
        event_id = self._emit(team_id, "proposal.confirmed", record)
        record["confirmation_events"][actor.id] = event_id
        self._save_version(record)
        receipt = self._proposal_receipt(record, event_id, actor_id=actor.id)
        if not receipt["pending_member_ids"]:
            self._notify_proposal(team_id, actor, members, event_id, record, [record["proposer_id"]])
        return receipt

    def _close(self, team_id, actor, members, record, operation, body):
        if operation == "reject_proposal":
            if actor.id not in record["required_member_ids"]:
                raise CollaborationForbidden("Only a commitment party can reject this version")
            status = "rejected"
        else:
            if actor.id != record["proposer_id"]:
                raise CollaborationForbidden("Only this version's proposer can withdraw it")
            status = "withdrawn"
        record.update(status=status, reason=body.reason, closed_by=actor.id, closed_at=_now())
        self._save_version(record)
        event_id = self._emit(team_id, f"proposal.{status}", record)
        self._notify_proposal(team_id, actor, members, event_id, record, record["required_member_ids"])
        if record["task_id"] is None:
            self.plan.repair(record["goal_id"])
        return self._proposal_receipt(record, event_id)

    def _notify_task(self, team_id, actor, lead, members, task, source, event_id, event_type):
        title = "任务已登记" if event_type == "task.assigned" else "任务修订已登记"
        # Lead retains a visible receipt for awareness; only the owner has work to do.
        target_ids = list(dict.fromkeys([lead, task["terms"]["owner_id"]]))
        targets = [members[item] for item in target_ids if self._can_read(team_id, members[item], task)]
        completed = {members[lead].session_id} if lead != task["terms"]["owner_id"] else set()
        if task["terms"]["input_version_ids"]:
            message_ids = [self._notify(
                team_id, actor, event_id, recipient=target.id, targets=[target.session_id], text=title,
                mentions=[lead] if target.id == lead else [], purpose=event_type, completed_targets=completed,
            ) for target in targets]
            return message_ids[0]
        recipient = None
        if source["recipient_id"] is not None:
            recipient = source["recipient_id"] if source["sender_id"] == actor.id else source["sender_id"]
        return self._notify(team_id, actor, event_id, recipient=recipient,
                            targets=[target.session_id for target in targets], text=title, mentions=[lead],
                            purpose=event_type, completed_targets=completed)

    def _register(self, team_id, actor, lead, members, record, source, operation):
        initial = record["task_id"] is None
        if initial != (operation == "assign_task"):
            raise CollaborationInvalid("Choose the registration command for the proposal type")
        missing = sorted(set(record["required_member_ids"]) - set(record["confirmation_ids"]))
        if missing:
            raise DelegationConflict("All commitment parties must confirm this version", {"pending_member_ids": missing})
        current = self._check_basis(team_id, actor, record["task_id"], record["base_revision"])
        self._validate_terms(team_id, actor, members, record)
        revision = 1 if initial else current["revision"] + 1
        task_id = uuid4().hex if initial else current["id"]
        terms = record["terms"]
        task = {
            "id": task_id, "team_id": team_id, "goal_id": record["goal_id"], "terms": terms,
            "revision": revision, "dispatcher_id": record["dispatcher_id"], "registrar_id": actor.id,
            "source_message_id": record["source_message_id"], "proposal_id": record["id"],
            "proposal_version": record["version"], "created_at": _now(),
            "required_input_version_ids": record.get("required_input_version_ids", []),
            "status": "waiting_dependencies" if terms["dependency_ids"] else "ready",
            "readers": sorted(self._parties(record["dispatcher_id"], terms) | {lead}),
        }
        dependency_before = self.results.dependency_snapshot(current) if not initial else {}
        if initial:
            self.db.execute("INSERT INTO delegation_tasks VALUES (?, ?, ?, ?)",
                            (task_id, team_id, record["goal_id"], revision))
        else:
            self.db.execute("UPDATE delegation_tasks SET revision = ? WHERE id = ?", (revision, task_id))
        self.db.execute("INSERT INTO delegation_revisions VALUES (?, ?, ?)", (task_id, revision, json.dumps(task)))
        if not initial:
            self.results.notify_dependency_changes(task, dependency_before, actor, members)
        if terms["dependency_ids"] and self.results.status(task) == "ready":
            self.results.mark_ready_notice(task)
        event_type = "task.assigned" if initial else "task.updated"
        event_id = self._emit(team_id, event_type, {**task, "status": self.results.status(task)})
        message_id = self._notify_task(team_id, actor, lead, members, task, source, event_id, event_type)
        receipt = {"proposal_id": record["id"], "version": record["version"], "task_id": task_id,
                   "revision": revision, "event_id": event_id, "notification_message_id": message_id}
        record.update(status="registered", registration=receipt, registered_task_id=task_id)
        self._save_version(record)
        if initial:
            self.plan.registered(team_id, lead, members, task)
        return receipt

    def _change(self, team_id, actor, lead, members, operation, proposal_id, body, terms, assistant, automated):
        record = self._visible_proposal(team_id, actor, proposal_id)
        if assistant is not None:
            self._check_assistant_scope(assistant, record["task_id"], record["scope_id"])
        if body.expected_version != record["version"]:
            raise DelegationConflict("Proposal version changed", {
                "expected_version": body.expected_version, "current_version": record["version"],
            })
        if record["status"] == "registered" and operation in REGISTRATION_OPERATIONS:
            same_kind = (record["task_id"] is None) == (operation == "assign_task")
            if same_kind:
                return record["registration"]
        if record["status"] != "open":
            raise DelegationConflict("Proposal version is closed")
        _, source = self._goal(team_id, actor, record["goal_id"], active=True)
        if operation == "counter_proposal":
            # Each counter clears confirmations and generates fresh deliveries.
            # Use the persisted proposal version so restarts and alternating
            # participants cannot renew this allowance. Keep manual negotiation.
            if automated:
                if record["version"] > MAX_AUTOMATED_COUNTERS:
                    raise DelegationConflict("Counteroffer limit reached. Confirm if acceptable, reject or withdraw.")
                if terms == record["terms"] and body.base_revision in (None, record["base_revision"]):
                    raise CollaborationInvalid("Identical terms. Confirm this version if acceptable or reject it.")
            return self._counter(team_id, actor, lead, members, record, body, terms, assistant)
        if operation == "confirm_proposal":
            return self._confirm(team_id, actor, members, record)
        if operation in {"reject_proposal", "withdraw_proposal"}:
            return self._close(team_id, actor, members, record, operation, body)
        if operation in REGISTRATION_OPERATIONS:
            return self._register(team_id, actor, lead, members, record, source, operation)
        raise CollaborationInvalid("Unknown delegation operation")

    def command(self, team_id, actor, operation, body, *, proposal_id=None, assistant=None, automated=False):
        payload = body.model_dump(exclude={"request_id"})
        terms = body.terms.normalized() if hasattr(body, "terms") else None
        if terms is not None:
            payload["terms"] = terms
        caller_id = actor.id if assistant is None else assistant.session_id
        key = (team_id, caller_id, operation, body.request_id)
        digest = self.collaboration._digest({"proposal_id": proposal_id, "body": payload})
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            team = self.collaboration.team(team_id, actor)
            members = {item["member_id"]: Principal(item["member_id"], team_id, item["session_id"])
                       for item in team["members"]}
            if members.get(actor.id) != actor:
                raise CollaborationForbidden("A formal member is required")
            if assistant is not None and (
                assistant.parent_session_id != actor.session_id or assistant.team_id != team_id
                or operation not in DRAFT_OPERATIONS or operation not in assistant.allowed_tools
            ):
                raise CollaborationForbidden("Assistant cannot perform this operation")
            replay = self.collaboration._replay(key, digest)
            if replay is not None:
                record = self._visible_proposal(team_id, actor, replay["proposal_id"], replay["version"])
                if assistant is not None:
                    self._check_assistant_draft(assistant, record)
                return replay
            lead = team["lead_member_id"]
            try:
                if operation == "create_proposal":
                    receipt = self._create(team_id, actor, lead, members, body, terms, assistant)
                else:
                    receipt = self._change(team_id, actor, lead, members, operation, proposal_id, body, terms,
                                           assistant, automated)
            except ArtifactNotFound as exc:
                raise TeamNotFound("Input version not found") from exc
            self.collaboration._save_receipt(key, digest, receipt)
            return receipt
