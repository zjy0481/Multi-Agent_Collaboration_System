"""Bind a human decision to a single Git push and reconcile uncertain results."""

import asyncio
import json
import logging
import time
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, StringConstraints, ValidationError

from .collaboration import CollaborationForbidden, CollaborationInvalid, Command, ObjectId, RequestId
from .git_executor import GitActionError
from .github_executor import TASK_BRANCH_PREFIX
from .local_auth import OPERATOR_ID, Principal
from .sandbox import SandboxError
from .teams import TeamConflict, TeamNotFound
from .workspace import WorkspaceNotFound

logger = logging.getLogger(__name__)
Repository = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")]
GitRef = Annotated[str, StringConstraints(min_length=12, max_length=200)]
CommitId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{40}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
GitPath = Annotated[str, StringConstraints(min_length=1, max_length=240)]


class CommitContent(Command):
    paths: list[GitPath] = Field(min_length=1, max_length=32)
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class CommitInput(CommitContent):
    repository: Repository
    ref: GitRef


class PushRequest(Command):
    request_id: RequestId
    sha: CommitId


class PushInput(PushRequest):
    repository: Repository
    ref: GitRef


class ApprovalInput(PushInput):
    action: Literal["push"]
    digest: Digest
    decision: Literal["approve", "reject"]


class ActionInput(Command):
    action_id: ObjectId


TOOLS = {
    "create_git_commit": (CommitInput, "Create a Git commit for a configured repository/ref using selected "
                          "relative paths in the active private workspace. This does not push."),
    "request_push": (PushInput, "Request the user's approval to push a commit from this work to the exact "
                     "configured repository and full refs/heads/ ref. Supply a stable request_id."),
    "get_git_action": (ActionInput, "Read the push or approval status for one of your Git actions."),
}
TASK_BRANCH_TOOLS = {
    "prepare_git_branch": (Command, "When this task requires a separate Git branch or GitHub delivery, prepare its "
                           "local task branch in the host-configured repository. Reuse the branch on follow-up work. "
                           "Returns the repository, ref and current SHA. This does not publish anything."),
    "create_git_commit": (CommitContent, "Commit selected relative paths from the active private workspace to the "
                          "current task's local Git branch. The platform selects and prepares the branch automatically."),
    "request_push": (PushRequest, "Request the user's approval to publish a commit created in this work to the "
                     "current task's GitHub branch. The first approved push creates the remote branch. "
                     "Supply a stable request_id and the SHA returned by create_git_commit."),
    "get_git_action": TOOLS["get_git_action"],
}
BINDING_FIELDS = ("action", "repository", "ref", "sha", "digest")


class GitApprovals:
    def __init__(self, runtime, collaboration, workspace, executor):
        self.runtime = runtime
        self.db = runtime.db
        self.chat = collaboration
        self.workspace = workspace
        self.executor = executor
        self.task_repository = executor.task_branch_repository
        self.tools = TASK_BRANCH_TOOLS if self.task_repository is not None else TOOLS
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS git_commits (
                turn_id TEXT NOT NULL REFERENCES scheduled_turns(turn_id),
                repository TEXT NOT NULL,
                ref TEXT NOT NULL,
                sha TEXT NOT NULL,
                target_identity TEXT NOT NULL,
                work_scope TEXT,
                PRIMARY KEY (turn_id, repository, ref, sha)
            );
            CREATE TABLE IF NOT EXISTS git_actions (
                action_id TEXT PRIMARY KEY,
                approval_id TEXT NOT NULL UNIQUE,
                team_id TEXT NOT NULL REFERENCES teams(team_id),
                member_id TEXT NOT NULL,
                session_id TEXT NOT NULL REFERENCES members(session_id),
                turn_id TEXT NOT NULL REFERENCES scheduled_turns(turn_id),
                call_id TEXT NOT NULL,
                request_id TEXT NOT NULL,
                action TEXT NOT NULL CHECK (action = 'push'),
                repository TEXT NOT NULL,
                ref TEXT NOT NULL,
                sha TEXT NOT NULL,
                target_identity TEXT NOT NULL,
                digest TEXT NOT NULL,
                status TEXT NOT NULL,
                notice_id TEXT NOT NULL REFERENCES team_messages(id),
                decision TEXT,
                decision_request_id TEXT,
                attempt TEXT,
                work_scope TEXT,
                verify_attempts INTEGER NOT NULL DEFAULT 0,
                verify_after REAL,
                UNIQUE (session_id, request_id)
            );
            CREATE INDEX IF NOT EXISTS git_actions_status ON git_actions(status);
        """)
        for table, columns in (("git_commits", {"work_scope": "TEXT"}),
                               ("git_actions", {"work_scope": "TEXT", "verify_attempts": "INTEGER NOT NULL DEFAULT 0",
                                                "verify_after": "REAL"})):
            existing = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
            for column, definition in columns.items():
                if column not in existing:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _view(self, row):
        fields = ("action_id", "approval_id", "member_id", "turn_id", "call_id", "status", *BINDING_FIELDS)
        view = {key: row[key] for key in fields}
        remote = self.executor.remote_repository(row["repository"], row["target_identity"])
        if remote is not None:
            view["remote_repository"] = remote
        return view

    def list_pending(self, team_id, actor):
        self.chat.team(team_id, actor)
        return [self._view(row) for row in self.db.execute("""
            SELECT * FROM git_actions WHERE team_id = ? AND status = 'awaiting_approval' ORDER BY rowid
        """, (team_id,))]

    def get_action(self, team_id, actor, action_id):
        self.chat.team(team_id, actor)
        row = self.db.execute("""
            SELECT * FROM git_actions WHERE team_id = ? AND action_id = ? AND (? OR session_id = ?)
        """, (team_id, action_id, actor.is_operator, actor.session_id)).fetchone()
        if row is None:
            raise TeamNotFound("Git action not found")
        return self._view(row)

    def tools_for(self, role, scheduled):
        if self.chat.auth.member(role) is None:
            return []
        return [{"type": "function", "function": {
            "name": name, "description": description, "parameters": schema.model_json_schema(),
        }} for name, (schema, description) in self.tools.items() if scheduled or name == "get_git_action"]

    def handles(self, name):
        return name in self.tools

    def _delivery(self, turn_id):
        return self.db.execute("""
            SELECT d.* FROM scheduled_turns s JOIN message_deliveries d USING (event_id, session_id, purpose)
            WHERE s.turn_id = ?
        """, (turn_id,)).fetchone()

    def _thread_scope(self, actor, delivery):
        # A task notification wins over its goal. Ordinary follow-ups use their
        # source assignment or root message. Git result notices resume the same scope.
        scope = self.db.execute("""
            WITH RECURSIVE thread(id, reply_to, seq, depth) AS (
                SELECT id, reply_to, seq, 0 FROM team_messages WHERE team_id = :team AND id = :message
                UNION ALL
                SELECT parent.id, parent.reply_to, parent.seq, thread.depth + 1 FROM thread
                LEFT JOIN git_actions a ON a.notice_id = thread.id AND a.team_id = :team
                LEFT JOIN scheduled_turns s ON s.turn_id = a.turn_id
                LEFT JOIN message_deliveries d USING (event_id, session_id, purpose)
                LEFT JOIN human_questions q ON q.question_id = thread.id
                LEFT JOIN message_deliveries original ON original.event_id = q.work_event_id
                    AND original.session_id = q.session_id AND original.purpose = q.work_purpose
                JOIN team_messages parent ON parent.id = COALESCE(original.message_id, thread.reply_to, d.message_id)
                    AND parent.team_id = :team AND parent.seq < thread.seq
            )
            SELECT COALESCE(task.id, goal.source_message_id, thread.id) AS scope, task.id AS task_id,
                   json_extract(de.data, '$.revision') AS task_revision FROM thread
            LEFT JOIN delegation_notifications n ON n.message_id = thread.id
            LEFT JOIN collaboration_events e ON e.seq = n.event_id AND e.type LIKE 'task.%'
            LEFT JOIN delegation_tasks task ON task.id = e.object_id AND task.team_id = :team
            LEFT JOIN delegation_events de ON de.seq = e.seq
            LEFT JOIN message_goal_scopes g ON g.message_id = thread.id
            LEFT JOIN team_goals goal ON goal.id = g.goal_id AND goal.team_id = :team
            ORDER BY task.id IS NOT NULL DESC, goal.source_message_id IS NOT NULL DESC,
                     CASE WHEN task.id IS NOT NULL OR goal.source_message_id IS NOT NULL
                          THEN thread.depth ELSE -thread.depth END
            LIMIT 1
        """, {"team": actor.team_id, "message": delivery["message_id"]}).fetchone()
        if scope is None:
            raise CollaborationForbidden("No task scope is associated with the current work")
        return scope

    def _task_target(self, actor, delivery):
        scope = self._thread_scope(actor, delivery)
        return {"repository": self.task_repository, "ref": TASK_BRANCH_PREFIX + scope["scope"]}

    def _work_scope(self, actor, turn_id, delivery):
        """Bind Git work to the revision selected by its real message ancestry."""
        work = self.runtime.recovery.scheduled(turn_id)
        checkpoint = self.runtime.journal.checkpoint(turn_id)
        if (not work or work["team_id"] != actor.team_id or work["role"] != actor.session_id
                or self.chat.auth.member(actor.session_id) != actor or not checkpoint or not checkpoint["history"]):
            raise CollaborationForbidden("The execution scope is no longer active")
        payload = json.loads(checkpoint["history"][0]["content"])
        if not self.runtime.recovery.current(work, payload):
            raise CollaborationForbidden("The task or permission changed")

        scope = self._thread_scope(actor, delivery)
        bound = {"source": scope["scope"], "actor": actor.id, "task_id": scope["task_id"]}
        task = payload.get("task")
        if task and (task["id"] != scope["task_id"] or task["revision"] != scope["task_revision"]):
            raise CollaborationForbidden("The work has a different task revision")
        if scope["task_id"] is not None:
            delegation = self.chat.delegation
            live = delegation._visible_task(actor.team_id, actor, scope["task_id"])
            status = delegation.results.status(live)
            may_replace = (status == "needs_recheck"
                           and delegation.results.recheck_action(live) == (actor.id, "replace_result"))
            if (live["revision"] != scope["task_revision"] or actor.id != live["terms"]["owner_id"]
                    or (status not in {"assigned", "ready", "returned"} and not may_replace)
                    or not self.chat.goal_lifecycle.scope_is_open(live["goal_id"])):
                raise CollaborationForbidden("Only the current task owner may write Git in the implementation phase")
            latest = delegation.results._latest(live["id"], live["revision"])
            bound.update(revision=live["revision"], phase=status,
                         submission_id=latest["id"] if latest else None,
                         review_id=latest["review"]["id"] if latest and latest["review"] else None,
                         dependencies=self.chat._digest(delegation.results._owner_outputs(live)))
        return json.dumps(bound, sort_keys=True)

    def _scope_matches(self, stored, current):
        # Old task actions cannot prove which revision/phase was authorized.
        # Legacy unscoped chat work retains its original replay contract.
        return stored == current or (stored is None and json.loads(current)["task_id"] is None)

    def _binding_digest(self, binding, scope):
        if scope is not None:
            binding = {**binding, "work_scope": json.loads(scope)}
        return self.chat._digest(binding)

    async def execute(self, role, turn_id, generation, call_id, name, raw_arguments):
        actor = self.chat.auth.member(role)
        if actor is None:
            return {"ok": False, "error": "Git actions require a formal member"}
        try:
            args = self.tools[name][0].model_validate_json(raw_arguments)
            if name == "get_git_action":
                result = self.get_action(actor.team_id, actor, args.action_id)
            else:
                delivery = self._delivery(turn_id)
                if delivery is None or delivery["session_id"] != role:
                    raise CollaborationForbidden("Git writes require currently scheduled work")
                if self.task_repository is not None:
                    binding = self._task_target(actor, delivery)
                    if name == "prepare_git_branch":
                        scope = self._require_active_work(actor, turn_id, generation)
                        sha = await asyncio.to_thread(self.executor.prepare_branch, role, **binding)
                        if self._require_active_work(actor, turn_id, generation) != scope:
                            raise CollaborationForbidden("The task scope changed during branch preparation")
                        result = {**binding, "sha": sha or None}
                        return {"ok": True, "result": result}
                    schema = PushInput if name == "request_push" else CommitInput
                    args = schema(**args.model_dump(), **binding)
                if name == "request_push":
                    result = self._request(actor, turn_id, generation, call_id, delivery, args)
                else:
                    result = await self._create_commit(actor, turn_id, generation, delivery, args)
            return {"ok": True, "result": result}
        except ValidationError:
            return {"ok": False, "error": "Invalid Git tool arguments"}
        except (CollaborationForbidden, CollaborationInvalid, TeamConflict, TeamNotFound,
                WorkspaceNotFound, GitActionError) as exc:
            return {"ok": False, "error": str(exc)}

    def _require_active_work(self, actor, turn_id, generation):
        delivery = self._delivery(turn_id)
        if (delivery is None or delivery["session_id"] != actor.session_id or delivery["status"] != "running"
                or not self.runtime.journal.current(turn_id, generation)):
            raise CollaborationForbidden("The work is no longer active")
        return self._work_scope(actor, turn_id, delivery)

    async def _create_commit(self, actor, turn_id, generation, delivery, args):
        scope = self._require_active_work(actor, turn_id, generation)
        workspace = self.workspace.actor(actor.session_id)
        if len(set(args.paths)) != len(args.paths):
            raise CollaborationInvalid("Duplicate commit paths")
        files = {}
        for path in args.paths:
            try:
                files[path] = await self.workspace._container_call(workspace, "read_file", self.workspace.sandbox.read_bytes,
                                                                 workspace.workspace_id, path)
            except (ValueError, OSError, SandboxError) as exc:
                raise GitActionError("Could not read the selected workspace file") from exc
        if self._require_active_work(actor, turn_id, generation) != scope:
            raise CollaborationForbidden("The task scope changed during file collection")
        target = self.executor.target_identity(args.repository)
        sha = await asyncio.to_thread(self.executor.create_commit, actor.session_id, args.repository, args.ref,
                                      files, args.message)
        if self.executor.target_identity(args.repository) != target:
            raise GitActionError("The configured Git repository changed during commit creation")
        self.workspace.actor(actor.session_id)
        with self.db:
            if self._require_active_work(actor, turn_id, generation) != scope:
                raise CollaborationForbidden("The task scope changed during commit creation")
            self.db.execute("""INSERT OR IGNORE INTO git_commits
                (turn_id, repository, ref, sha, target_identity, work_scope) VALUES (?, ?, ?, ?, ?, ?)""",
                (turn_id, args.repository, args.ref, sha, target, scope))
        return {"repository": args.repository, "ref": args.ref, "sha": sha}

    def _request(self, actor, turn_id, generation, call_id, delivery, args):
        binding = {"action": "push", **args.model_dump(exclude={"request_id"})}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.runtime.journal.current(turn_id, generation):
                raise CollaborationForbidden("The execution generation changed")
            existing = self.db.execute("SELECT * FROM git_actions WHERE session_id = ? AND request_id = ?",
                                       (actor.session_id, args.request_id)).fetchone()
            if existing:
                if existing["digest"] != self._binding_digest(binding, existing["work_scope"]):
                    raise TeamConflict("The request ID already binds different Git parameters")
                return {**self._view(existing), "pause": existing["turn_id"] == turn_id}
            scope = self._require_active_work(actor, turn_id, generation)
            digest = self._binding_digest(binding, scope)
            commit = self.db.execute("""
                SELECT target_identity, work_scope FROM git_commits
                WHERE turn_id = ? AND repository = ? AND ref = ? AND sha = ?
            """, (turn_id, args.repository, args.ref, args.sha)).fetchone()
            if commit is None or not self._scope_matches(commit["work_scope"], scope):
                raise CollaborationForbidden("Use a commit created for this repository and ref in the active work")

            action_id, approval_id = uuid4().hex, uuid4().hex
            notice = self.chat._create_message(
                actor.team_id, actor, recipient=OPERATOR_ID, text=f"Git push needs approval ({approval_id}).",
                kind="approval", mentions=[], reply_to=None,
            )
            self.db.execute("""
                INSERT INTO git_actions(action_id, approval_id, team_id, member_id, session_id, turn_id, call_id,
                    request_id, action, repository, ref, sha, target_identity, digest, status, notice_id, work_scope)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'push', ?, ?, ?, ?, ?, 'awaiting_approval', ?, ?)
            """, (action_id, approval_id, actor.team_id, actor.id, actor.session_id, turn_id, call_id, args.request_id,
                  args.repository, args.ref, args.sha, commit["target_identity"], digest, notice["message_id"], scope))
            self.db.execute("""UPDATE message_deliveries SET status = 'blocked'
                               WHERE (event_id, session_id, purpose) = (?, ?, ?)""",
                            (delivery["event_id"], delivery["session_id"], delivery["purpose"]))
            return {**self._view(self._action(action_id)), "pause": True}

    def _action(self, action_id):
        return self.db.execute("SELECT * FROM git_actions WHERE action_id = ?", (action_id,)).fetchone()

    def _current_scope(self, row):
        work = self.runtime.recovery.scheduled(row["turn_id"])
        if not work or work["delivery_status"] != "blocked" or work["team_id"] != row["team_id"]:
            return False
        actor = self.chat.auth.member(row["session_id"])
        if not actor or actor.id != row["member_id"] or work["role"] != actor.session_id:
            return False
        delivery = self._delivery(row["turn_id"])
        try:
            scope = self._work_scope(actor, row["turn_id"], delivery)
        except (CollaborationForbidden, CollaborationInvalid, TeamNotFound):
            return False
        if not self._scope_matches(row["work_scope"], scope):
            return False
        if self.task_repository is not None:
            target = self._task_target(actor, delivery)
            if any(row[key] != value for key, value in target.items()):
                return False
        binding = {key: row[key] for key in ("action", "repository", "ref", "sha")}
        if self._binding_digest(binding, row["work_scope"]) != row["digest"]:
            return False
        commit = self.db.execute("""
            SELECT work_scope FROM git_commits WHERE turn_id=? AND repository=? AND ref=? AND sha=? AND target_identity=?
        """, (row["turn_id"], row["repository"], row["ref"], row["sha"], row["target_identity"])).fetchone()
        return bool(commit and self._scope_matches(commit["work_scope"], scope))

    def _supersede(self, row):
        changed = self.db.execute("""UPDATE git_actions SET status='superseded'
            WHERE action_id=? AND status IN ('awaiting_approval','approved')""", (row["action_id"],))
        if not changed.rowcount:
            return
        delivery = self._delivery(row["turn_id"])
        if delivery:
            key = (delivery["event_id"], delivery["session_id"], delivery["purpose"])
            self.runtime.recovery.resolve_wait(*key)
            self.db.execute("""UPDATE message_deliveries SET status='cancelled'
                WHERE event_id=? AND session_id=? AND purpose=? AND status='blocked'""", key)
        self.db.execute("UPDATE turns SET status='interrupted' WHERE id=? AND status='waiting_approval'",
                        (row["turn_id"],))
        self.runtime._event(row["turn_id"], "approval.superseded", action_id=row["action_id"])

    def expire_obsolete(self):
        for row in self.db.execute("SELECT * FROM git_actions WHERE status='awaiting_approval'").fetchall():
            if not self._current_scope(row):
                self._supersede(row)

    def decide(self, approval_id, args):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT * FROM git_actions WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                raise TeamNotFound("Push approval not found")
            if any(row[key] != getattr(args, key) for key in BINDING_FIELDS):
                raise TeamConflict("The decision must match the original action, repository, ref, SHA and digest")
            if row["decision"] is not None:
                if row["decision"] != args.decision:
                    raise TeamConflict("This push already has a different decision")
                if row["status"] == "approved" and not self._current_scope(row):
                    self._supersede(row)
                    row = self._action(row["action_id"])
                if row["status"] == "superseded":
                    return self._view(row)
                return {**self._view(row), "status": "approved" if args.decision == "approve" else "rejected"}
            if row["status"] != "awaiting_approval":
                raise TeamConflict("This work is no longer waiting for approval")
            if self._current_scope(row):
                status = "approved" if args.decision == "approve" else "rejected"
                self.db.execute("""UPDATE git_actions SET status = ?, decision = ?, decision_request_id = ?
                                   WHERE action_id = ?""", (status, args.decision, args.request_id, row["action_id"]))
                if status == "rejected":
                    self._notify(row, status)
                return self._view(self._action(row["action_id"]))
            self._supersede(row)
        # Keep the cancellation even though this decision was rejected.
        raise TeamConflict("The task or permission changed. This approval is obsolete.")

    def _notify(self, row, status):
        principal = self.chat.auth.member(row["session_id"])
        if principal is None or principal.team_id != row["team_id"]:
            return
        delivery = self._delivery(row["turn_id"])
        if delivery is None or delivery["status"] not in {"blocked", "resolved"}:
            return
        data = {"action_id": row["action_id"], "status": status, "repository": row["repository"],
                "ref": row["ref"], "sha": row["sha"]}
        notice = self.chat._create_message(row["team_id"], Principal(OPERATOR_ID), recipient=principal.id,
                                           text="Git push outcome: " + json.dumps(data), kind="approval",
                                           mentions=[], reply_to=row["notice_id"])
        goal_id = self.chat.goal_for_message(row["team_id"], delivery["message_id"])
        if goal_id:
            self.db.execute("INSERT OR IGNORE INTO message_goal_scopes VALUES (?, ?)",
                            (notice["message_id"], goal_id))
        # An uncertain result may have already resumed the original work. A
        # later observation updates the visible facts without a second wake.
        if delivery["status"] != "blocked":
            return
        self.chat._deliver(notice, (row["session_id"],), "git.result")
        self.runtime.recovery.resolve_wait(delivery["event_id"], delivery["session_id"], delivery["purpose"])
        self.db.execute("""UPDATE message_deliveries SET status = 'resolved'
                           WHERE (event_id, session_id, purpose) = (?, ?, ?) AND status = 'blocked'""",
                        (delivery["event_id"], delivery["session_id"], delivery["purpose"]))

    async def _process(self, row, *, observe):
        action_id = row["action_id"]
        attempt = uuid4().hex
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            # Re-read the committed decision in the claim transaction. An uncertain
            # push is only observed, never resent even if its task subsequently changed.
            row = self._action(action_id)
            if not row or (not observe and (row["status"] != "approved" or row["decision"] != "approve")):
                return
            if observe and row["status"] not in ("executing", "pending_verification"):
                return
            if not observe and not self._current_scope(row):
                self._supersede(row)
                return
            claim = self.db.execute("""UPDATE git_actions SET status = 'executing', attempt = ?
                                       WHERE action_id = ? AND status = ? AND attempt IS ?""",
                                    (attempt, action_id, row["status"], row["attempt"]))
            if claim.rowcount != 1:
                return
        status = "failed"
        try:
            same_target = self.executor.target_identity(row["repository"]) == row["target_identity"]
            if not same_target:
                status = "pending_verification" if observe else "failed"
            elif observe:
                status = await asyncio.to_thread(self.executor.observe, row["repository"], row["ref"], row["sha"])
            else:
                delivery = self._delivery(row["turn_id"])
                actor = self.workspace.actor(row["session_id"])
                if delivery and delivery["status"] == "blocked" and actor.team_id == row["team_id"]:
                    status = await asyncio.to_thread(self.executor.push, row["session_id"], row["repository"],
                                                     row["ref"], row["sha"])
                    if status in {"succeeded", "pending_verification"}:
                        status = await asyncio.to_thread(self.executor.observe, row["repository"], row["ref"], row["sha"])
        except WorkspaceNotFound:
            pass
        except (GitActionError, OSError):
            status = "pending_verification"
        if status not in {"failed", "succeeded", "pending_verification"}:
            status = "pending_verification"
        with self.db:
            verify_attempts = row["verify_attempts"]
            verify_after = None
            if status == "pending_verification":
                verify_attempts += 1
                verify_after = time.time() + min(60, 2 ** min(verify_attempts - 1, 6))
            updated = self.db.execute("""UPDATE git_actions SET status = ?, verify_attempts = ?, verify_after = ?
                                        WHERE action_id = ? AND status = 'executing' AND attempt = ?""",
                                     (status, verify_attempts, verify_after, action_id, attempt))
            if updated.rowcount == 1 and status != row["status"]:
                self._notify(row, status)

    async def run(self):
        # An in-flight action found after restart is only observed. Other
        # uncertain actions keep their durable backoff across worker restarts.
        prefer_approved = False
        while True:
            observation = self.db.execute("""SELECT * FROM git_actions
                WHERE status = 'executing' OR (status = 'pending_verification'
                    AND (verify_after IS NULL OR verify_after <= ?))
                ORDER BY verify_after, rowid LIMIT 1""", (time.time(),)).fetchone()
            approved = self.db.execute("SELECT * FROM git_actions WHERE status = 'approved' ORDER BY rowid LIMIT 1").fetchone()
            # Alternate between both classes while they have work. A slow
            # observation may make others due, but cannot indefinitely defer approvals.
            if approved is not None and (prefer_approved or observation is None):
                await self._process(approved, observe=False)
                prefer_approved = False
            elif observation is not None:
                await self._process(observation, observe=True)
                prefer_approved = True
            else:
                await asyncio.sleep(0.10)
