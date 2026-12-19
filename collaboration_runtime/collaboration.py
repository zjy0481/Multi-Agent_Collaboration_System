"""Persistent chat, clarification, wake-up deliveries and initial goal registration."""

from datetime import datetime, timezone
import hashlib
import hmac
import json
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from . import goal_budget
from .chat_delivery import PrivateChatDelivery
from .progress import OWNER_DELIVERIES
from .workflow import activity as workflow_activity
from .local_auth import OPERATOR_ID, Principal
from .teams import TeamConflict, TeamNotFound
from .validation_feedback import validation_feedback


RequestId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
ObjectId = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12_000)]


class CollaborationForbidden(Exception):
    pass


class CollaborationInvalid(Exception):
    pass


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RequiredInput(Command):
    owner_id: ObjectId
    version_ids: Annotated[list[ObjectId], Field(min_length=1, max_length=100)]


class MessageFields(Command):
    request_id: RequestId
    text: Text
    recipient_id: ObjectId | None = None
    mentions: list[ObjectId] = Field(default_factory=list, max_length=100)
    reply_to: ObjectId | None = None
    goal_id: ObjectId | None = None


class MemberMessageInput(MessageFields):
    kind: Literal["chat", "progress", "correction"] = "chat"


class MessageInput(MessageFields):
    kind: Literal["chat", "progress", "assignment", "supplement", "correction", "nudge"] = "chat"
    required_inputs: Annotated[list[RequiredInput], Field(default_factory=list, max_length=100)]
    assignment_guidance: Annotated[str, StringConstraints(max_length=4000)] | None = None
    steer_active: bool = False


class GoalInput(Command):
    request_id: RequestId
    source_message_id: ObjectId
    prerequisite_goal_ids: Annotated[list[ObjectId], Field(default_factory=list, max_length=100)]


class ReadMessageInput(Command):
    message_id: ObjectId


class QuestionInput(Command):
    request_id: RequestId
    source_message_id: ObjectId
    text: Text
    private: bool = False


READABLE_MESSAGE = "(m.recipient_id IS NULL OR m.sender_id = :actor OR m.recipient_id = :actor)"
QUESTION_FIELDS = "q.question_id, q.asker_id, q.source_message_id, q.answer_message_id, q.closed_at"
# Assignment threads and explicit message scopes identify the original work.
# Keep earlier persisted associations stable if an unrelated chat is promoted.
QUESTION_ASSIGNMENTS = """
    WITH RECURSIVE question_sources(question_id, goal_id, message_id, reply_to, kind, scoped_goal) AS (
        SELECT q.question_id, q.goal_id, source.id, source.reply_to, source.kind, scope.goal_id
        FROM human_questions q JOIN team_messages source ON source.id = q.source_message_id
        LEFT JOIN message_goal_scopes scope ON scope.message_id = source.id
        WHERE source.team_id = :team AND (:question_id IS NULL OR q.question_id = :question_id)
        UNION ALL
        SELECT s.question_id, s.goal_id, parent.id, parent.reply_to, parent.kind, scope.goal_id
        FROM question_sources s JOIN team_messages parent ON parent.id = s.reply_to
        LEFT JOIN message_goal_scopes scope ON scope.message_id = parent.id
        WHERE s.kind <> 'assignment' AND s.scoped_goal IS NULL AND parent.team_id = :team
    ), question_assignments(question_id, assignment_id) AS (
        SELECT s.question_id, COALESCE(pinned.assignment_id,
            CASE WHEN s.kind = 'assignment' THEN s.message_id
                 ELSE COALESCE(explicit.source_message_id, p.assignment_id, g.source_message_id) END)
        FROM question_sources s LEFT JOIN team_goals g ON g.id = s.goal_id AND g.team_id = :team
        LEFT JOIN team_goals explicit ON explicit.id = s.scoped_goal AND explicit.team_id = :team
        LEFT JOIN assignment_promotions p ON p.source_id=s.message_id
        LEFT JOIN question_assignment_owners pinned ON pinned.question_id = s.question_id
        WHERE s.kind = 'assignment' OR s.reply_to IS NULL OR s.scoped_goal IS NOT NULL
    )
"""
CURSOR_WINDOW = 512
EVENT_BATCH_SIZE = 100


def _now():
    return datetime.now(timezone.utc).isoformat()


def _message(row):
    fields = dict(row)
    fields["mentions"] = json.loads(fields["mentions"])
    return fields


class CollaborationService:
    def __init__(self, db, teams, auth):
        self.db = db
        self.teams = teams
        self.auth = auth
        self.delegation = None
        self.delivery_requests = None
        self.delegation_tools = None
        self.goal_lifecycle = None
        self.runtime = None
        self.private_chat = PrivateChatDelivery(self)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS collaboration_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                team_id TEXT NOT NULL REFERENCES teams(team_id),
                type TEXT NOT NULL,
                object_id TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS collaboration_events_team ON collaboration_events(team_id, seq);
            CREATE TABLE IF NOT EXISTS report_execution_limits (
                collaboration_event_id INTEGER PRIMARY KEY REFERENCES collaboration_events(seq),
                last_execution_seq INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS team_messages (
                id TEXT PRIMARY KEY,
                team_id TEXT NOT NULL REFERENCES teams(team_id),
                seq INTEGER NOT NULL UNIQUE REFERENCES collaboration_events(seq),
                sender_id TEXT NOT NULL,
                recipient_id TEXT,
                text TEXT NOT NULL,
                kind TEXT NOT NULL,
                mentions TEXT NOT NULL,
                reply_to TEXT REFERENCES team_messages(id),
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS team_messages_order ON team_messages(team_id, seq);
            CREATE TABLE IF NOT EXISTS assignment_guidance (
                message_id TEXT PRIMARY KEY REFERENCES team_messages(id),
                guidance TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS assignment_promotions (
                source_id TEXT PRIMARY KEY REFERENCES team_messages(id),
                assignment_id TEXT NOT NULL UNIQUE REFERENCES team_messages(id)
            );
            CREATE TABLE IF NOT EXISTS private_chat_reply_receipts (
                source_id TEXT PRIMARY KEY REFERENCES team_messages(id),
                reply_id TEXT NOT NULL REFERENCES team_messages(id)
            );
            CREATE TABLE IF NOT EXISTS team_goals (
                id TEXT PRIMARY KEY,
                team_id TEXT NOT NULL REFERENCES teams(team_id),
                source_message_id TEXT NOT NULL UNIQUE REFERENCES team_messages(id),
                status TEXT NOT NULL CHECK (status IN ('active', 'queued', 'completed', 'cancelled', 'failed', 'timed_out')),
                revision INTEGER NOT NULL,
                seq INTEGER NOT NULL UNIQUE REFERENCES collaboration_events(seq),
                created_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_goal ON team_goals(team_id) WHERE status = 'active';
            CREATE INDEX IF NOT EXISTS team_goals_order ON team_goals(team_id, seq);
            CREATE TABLE IF NOT EXISTS message_goal_scopes (
                message_id TEXT PRIMARY KEY REFERENCES team_messages(id),
                goal_id TEXT NOT NULL REFERENCES team_goals(id)
            );
            CREATE TABLE IF NOT EXISTS message_deliveries (
                event_id INTEGER NOT NULL REFERENCES collaboration_events(seq),
                message_id TEXT NOT NULL REFERENCES team_messages(id),
                session_id TEXT NOT NULL REFERENCES members(session_id),
                purpose TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                PRIMARY KEY (event_id, session_id, purpose)
            );
            CREATE TABLE IF NOT EXISTS supplement_inputs (
                message_id TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                status TEXT NOT NULL, PRIMARY KEY(message_id, session_id)
            );
            CREATE INDEX IF NOT EXISTS supplement_inputs_queued_turn ON supplement_inputs(turn_id)
                WHERE status = 'queued';
            CREATE INDEX IF NOT EXISTS message_deliveries_inbox ON message_deliveries(session_id, status, event_id);
            CREATE TABLE IF NOT EXISTS human_questions (
                question_id TEXT PRIMARY KEY REFERENCES team_messages(id),
                asker_id TEXT NOT NULL,
                source_message_id TEXT NOT NULL REFERENCES team_messages(id),
                work_event_id INTEGER NOT NULL,
                session_id TEXT NOT NULL,
                work_purpose TEXT NOT NULL,
                answer_message_id TEXT UNIQUE REFERENCES team_messages(id),
                goal_id TEXT,
                closed_at TEXT,
                FOREIGN KEY (work_event_id, session_id, work_purpose)
                    REFERENCES message_deliveries(event_id, session_id, purpose)
            );
            CREATE INDEX IF NOT EXISTS human_questions_source ON human_questions(source_message_id);
            CREATE INDEX IF NOT EXISTS human_questions_work
                ON human_questions(work_event_id, session_id, work_purpose, answer_message_id);
            CREATE TABLE IF NOT EXISTS question_assignment_owners (
                question_id TEXT PRIMARY KEY REFERENCES human_questions(question_id),
                assignment_id TEXT NOT NULL REFERENCES team_messages(id)
            );
            CREATE TABLE IF NOT EXISTS clarification_corrections (
                message_id TEXT PRIMARY KEY REFERENCES team_messages(id),
                question_id TEXT NOT NULL REFERENCES human_questions(question_id)
            );
            CREATE TABLE IF NOT EXISTS collaboration_requests (
                team_id TEXT NOT NULL REFERENCES teams(team_id),
                actor_id TEXT NOT NULL,
                operation TEXT NOT NULL,
                request_id TEXT NOT NULL,
                digest TEXT NOT NULL,
                receipt TEXT NOT NULL,
                PRIMARY KEY (team_id, actor_id, operation, request_id)
            );
        """)
        question_columns = {
            row["name"] for row in self.db.execute("PRAGMA table_info(human_questions)")
        }
        if "goal_id" not in question_columns:
            self.db.execute("ALTER TABLE human_questions ADD COLUMN goal_id TEXT")
        if "closed_at" not in question_columns:
            self.db.execute("ALTER TABLE human_questions ADD COLUMN closed_at TEXT")
        goal_budget.ensure_tables(self.db)

    def team(self, team_id: str, actor: Principal):
        if not actor.is_operator and actor.team_id != team_id:
            raise TeamNotFound("Team not found")
        return self.teams.get(team_id)

    def list_teams(self, actor: Principal):
        if not actor.is_operator:
            team = self.team(actor.team_id, actor)
            return [{"team_id": team["team_id"], "name": team["name"]}]
        return [
            {"team_id": row["team_id"], "name": json.loads(row["details"])["name"]}
            for row in self.db.execute("SELECT team_id, details FROM teams ORDER BY rowid")
        ]

    @staticmethod
    def participants(team):
        return [{"id": OPERATOR_ID, "name": "用户"}] + [
            {"id": member["member_id"], "name": member["name"]} for member in team["members"]
        ]

    def activity(self, team_id):
        """Report work state without exposing a member's input, turn or workspace."""
        team = self.teams.get(team_id)
        current = dict(self.db.execute("""
            SELECT session_id, CASE
                WHEN EXISTS (SELECT 1 FROM turns WHERE role=m.session_id AND status='running') THEN 'running'
                WHEN EXISTS (SELECT 1 FROM message_deliveries d
                    JOIN scheduled_turns s USING (event_id, session_id, purpose)
                    JOIN turns t ON t.id=s.turn_id
                    WHERE d.session_id=m.session_id AND d.status IN ('blocked','waiting_approval')
                    AND t.status='waiting_approval') THEN 'waiting_approval'
                WHEN EXISTS (SELECT 1 FROM human_questions q WHERE q.session_id=m.session_id
                    AND q.answer_message_id IS NULL AND q.closed_at IS NULL) THEN 'waiting_human'
                WHEN EXISTS (SELECT 1 FROM message_deliveries d WHERE d.session_id=m.session_id
                    AND d.status='pending') THEN 'queued'
                WHEN EXISTS (SELECT 1 FROM message_deliveries d WHERE d.session_id=m.session_id
                    AND d.status IN ('running','blocked')) THEN 'paused'
                ELSE 'idle' END
            FROM members m WHERE team_id=?
        """, (team_id,)))
        assignments = dict(self.db.execute("""
            SELECT m.id, CASE WHEN f.outcome='cancelled' THEN 'cancelled'
                WHEN f.outcome='failed' THEN 'registration_failed'
                WHEN MAX(d.status='running') THEN 'running'
                WHEN MAX(d.status='waiting_approval' OR
                    (d.status='blocked' AND t.status='waiting_approval')) THEN 'waiting_approval'
                WHEN MAX(d.status='blocked') THEN 'blocked'
                WHEN MAX(d.status='pending') THEN 'pending'
                WHEN MAX(d.status='failed') THEN 'failed'
                WHEN MAX(d.status='cancelled') THEN 'cancelled'
                ELSE 'delivered' END
            FROM team_messages m LEFT JOIN message_deliveries d ON d.event_id=m.seq
            LEFT JOIN scheduled_turns s USING (event_id, session_id, purpose)
            LEFT JOIN turns t ON t.id=s.turn_id
            LEFT JOIN goal_terminal_facts f ON f.source_message_id=m.id
            WHERE m.team_id=? AND m.sender_id=? AND m.kind='assignment'
                AND NOT EXISTS (SELECT 1 FROM team_goals g WHERE g.source_message_id=m.id)
            GROUP BY m.id
        """, (team_id, OPERATOR_ID)))
        members = [{"id": m["member_id"], "name": m["name"], "role_id": m["role_id"],
                    "status": current[m["session_id"]]} for m in team["members"]]
        result = {"version": team["contract"]["version"], "members": members, "assignments": assignments}
        if promotable := self._promotable(team_id):
            result["promotable"] = promotable
        promotions = dict(self.db.execute("""SELECT p.source_id,p.assignment_id FROM assignment_promotions p
                        JOIN team_messages m ON m.id=p.source_id WHERE m.team_id=?""", (team_id,)))
        if promotions:
            result["promotions"] = promotions
        if self.runtime is not None:
            workflow = workflow_activity(self.runtime, team_id, members)
            if workflow:
                result["workflow"] = workflow
            environment = getattr(self.runtime, "environment", None)
            if environment is not None and (requests := environment.requests(team_id)):
                result["environment_requests"] = requests
        if requests := goal_budget.pending_requests(self.db, team_id):
            result["budget_requests"] = requests
        return result

    def decide_budget_request(self, team_id, actor, pause_id, decision):
        return goal_budget.decide(self, team_id, actor, pause_id, decision)

    def _event(self, team_id, event_type, object_id):
        return self.db.execute(
            "INSERT INTO collaboration_events(team_id, type, object_id) VALUES (?, ?, ?)",
            (team_id, event_type, object_id),
        ).lastrowid

    def mark_execution_limit(self, event_id):
        """Freeze the runtime log position in the same transaction as a scope change."""
        self.db.execute("""INSERT INTO report_execution_limits
                           SELECT ?, COALESCE(MAX(seq), 0) FROM events""", (event_id,))

    def _message_for(self, team_id, actor, message_id):
        row = self.db.execute(f"""
            SELECT m.* FROM team_messages m
            WHERE m.team_id = :team AND m.id = :message AND {READABLE_MESSAGE}
        """, {"team": team_id, "message": message_id, "actor": actor.id}).fetchone()
        if row is None:
            raise TeamNotFound("Message not found")
        return _message(row)

    def get_message(self, team_id, actor, message_id):
        self.team(team_id, actor)
        return self._message_for(team_id, actor, message_id)

    def _replay(self, key, digest):
        row = self.db.execute("""
            SELECT digest, receipt FROM collaboration_requests
            WHERE team_id = ? AND actor_id = ? AND operation = ? AND request_id = ?
        """, key).fetchone()
        if row is None:
            return None
        if row["digest"] != digest:
            raise TeamConflict("Request ID was already used with different parameters")
        return json.loads(row["receipt"])

    def _save_receipt(self, key, digest, receipt):
        self.db.execute("INSERT INTO collaboration_requests VALUES (?, ?, ?, ?, ?, ?)",
                        (*key, digest, json.dumps(receipt)))

    @staticmethod
    def _digest(payload):
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    def _create_message(self, team_id, actor, *, recipient, text, kind, mentions, reply_to):
        message_id = uuid4().hex
        seq = self._event(team_id, "message.created", message_id)
        self.db.execute("""
            INSERT INTO team_messages(id, team_id, seq, sender_id, recipient_id, text, kind, mentions, reply_to, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (message_id, team_id, seq, actor.id, recipient, text, kind, json.dumps(mentions), reply_to, _now()))
        return {"message_id": message_id, "seq": seq, "event_id": seq}

    def _deliver(self, message, sessions, purpose, *, status="pending"):
        self.db.executemany("""
            INSERT INTO message_deliveries(event_id, message_id, session_id, purpose, status) VALUES (?, ?, ?, ?, ?)
        """, [(message["event_id"], message["message_id"], session, purpose, status) for session in sessions])

    def ask_human(self, team_id, actor, body: QuestionInput, *, work_message_id=None, work_turn_id=None):
        if actor.session_id is None:
            raise CollaborationForbidden("Only a formal member can request a clarification")
        key = (team_id, actor.id, "ask_human", body.request_id)
        digest = self._digest(body.model_dump(exclude={"request_id"}))
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.team(team_id, actor)
            replay = self._replay(key, digest)
            if replay is not None:
                return replay
            source = self._message_for(team_id, actor, body.source_message_id)
            if source["recipient_id"] and OPERATOR_ID not in {source["sender_id"], source["recipient_id"]}:
                raise CollaborationForbidden("The user cannot read this private work message")
            work_id = work_message_id or source["id"]
            if work_turn_id is not None:
                # A queued brief and its later activation share a message.
                # Only the delivery actually running this turn may be paused.
                work = self.db.execute("""
                    SELECT d.event_id, d.message_id, d.session_id, d.purpose FROM scheduled_turns s
                    JOIN message_deliveries d USING (event_id, session_id, purpose)
                    WHERE s.turn_id=? AND d.message_id=? AND d.session_id=? AND d.status='running'
                """, (work_turn_id, work_id, actor.session_id)).fetchone()
            else:
                work = self.db.execute("""
                    SELECT event_id, message_id, session_id, purpose FROM message_deliveries
                    WHERE message_id = ? AND session_id = ? AND status IN ('pending', 'running', 'blocked')
                """, (work_id, actor.session_id)).fetchone()
            if work is None:
                raise CollaborationInvalid("The clarification must reference work delivered to this session")
            if self.db.execute("SELECT 1 FROM assignment_promotions WHERE source_id=?", (source["id"],)).fetchone():
                raise CollaborationInvalid("The group request has become an assignment. Use the assignment delivery.")
            # A repaired proposal reuses the assignment as its visible message.
            # It still needs a current proposal and an authorized participant.
            delegated = work_id != source["id"] or work["purpose"] == "delegation.proposal"
            if delegated:
                origin = self.original_delivery(work)
                context = self.delegation.execution_context(origin["message_id"], actor) if self.delegation else None
                task = (context or {}).get("task") or {}
                owner = False
                if task and origin["purpose"] in OWNER_DELIVERIES:
                    live = self.delegation._visible_task(team_id, actor, task["id"])
                    owner = (live["revision"] == task["revision"] and live["terms"]["owner_id"] == actor.id
                             and self.delegation.results.status(live) in ("assigned", "ready", "returned"))
                review = bool(origin["purpose"] == "task.submitted" and (context or {}).get("review_request"))
                lead = self.teams.get(team_id)["lead_member_id"] == actor.id
                lead_brief = (lead and origin["purpose"] in ("message", "goal.active", "goal.close_ready", "goal.plan")
                              and origin["message_id"] == source["id"])
                if lead and origin["purpose"] == "task.approved" and task:
                    live = self.delegation._visible_task(team_id, actor, task["id"])
                    lead_brief = (live["revision"] == task["revision"]
                                  and self.delegation.results.status(live) == "accepted"
                                  and live["source_message_id"] == source["id"])
                recheck = (origin["purpose"] == "task.needs_recheck" and
                           ((context or {}).get("recheck") or {}).get("action") in ("return_submission", "replace_result"))
                replan = False
                if lead and task and origin["purpose"] == "task.replan":
                    live = self.delegation._visible_task(team_id, actor, task["id"])
                    replan = (live["revision"] == task["revision"]
                              and self.goal_lifecycle.scope_is_open(live["goal_id"]))
                task_brief = (owner or review or recheck or replan) and task.get("source_message_id") == source["id"]
                proposal_brief = False
                if origin["purpose"] == "delegation.proposal" and self.delegation:
                    proposal = self._proposal_input(origin, actor)["proposal"]
                    live = self.delegation._visible_proposal(team_id, actor, proposal["id"])
                    proposal_brief = (live["version"] == proposal["version"] and live["status"] == "open"
                                      and live["source_message_id"] == source["id"]
                                      and (actor.id in live["required_member_ids"] or actor.id == live["proposer_id"]))
                if (not (lead_brief or task_brief or proposal_brief)
                        or source["kind"] != "assignment" or source["sender_id"] != OPERATOR_ID):
                    raise CollaborationInvalid("The question must reference the current task's original assignment")
                self._message_for(team_id, Principal(OPERATOR_ID), source["id"])

            goal_id = self.goal_for_message(team_id, source["id"])
            recipient = OPERATOR_ID if delegated or body.private or source["recipient_id"] else None
            text, reply_to = self.private_chat.outgoing(work_turn_id, actor, recipient, body.text,
                                                        source["id"], question=True)
            posted = self._create_message(team_id, actor, recipient=recipient, text=text,
                                          kind="question", mentions=[], reply_to=reply_to)
            question_id = posted["message_id"]
            work_key = (work["event_id"], actor.session_id, work["purpose"])
            self.db.execute("""
                INSERT INTO human_questions
                    (question_id, asker_id, source_message_id, work_event_id, session_id, work_purpose, goal_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (question_id, actor.id, source["id"], *work_key, goal_id))
            self.db.execute("""
                UPDATE message_deliveries SET status = 'blocked'
                WHERE event_id = ? AND session_id = ? AND purpose = ?
            """, work_key)
            question = {"question_id": question_id, "asker_id": actor.id, "source_message_id": source["id"],
                        "answer_message_id": None, "closed_at": None}
            receipt = {"question": question, "message": self._message_for(team_id, actor, question_id)}
            self._save_receipt(key, digest, receipt)
            return receipt

    def question_waiting(self, question_id):
        return self.db.execute("""
            SELECT 1 FROM human_questions WHERE question_id = ? AND answer_message_id IS NULL AND closed_at IS NULL
        """, (question_id,)).fetchone() is not None

    def _answer_question(self, team_id, question, answer):
        if question["answer_message_id"] is not None:
            raise TeamConflict("This question already has an answer. Reference the answer to send a correction.")
        self.db.execute("UPDATE human_questions SET answer_message_id = ? WHERE question_id = ?",
                        (answer["message_id"], question["question_id"]))
        if question["closed_at"] is not None or (
            self.goal_lifecycle is not None and self.goal_lifecycle.question_scope_ended(
                team_id, question["question_id"],
            )
        ):
            return
        work_key = (question["work_event_id"], question["session_id"], question["work_purpose"])
        still_blocked = self.db.execute("""
            SELECT 1 FROM human_questions
            WHERE work_event_id = ? AND session_id = ? AND work_purpose = ? AND answer_message_id IS NULL
        """, work_key).fetchone()
        if still_blocked is None:
            self.db.execute("""
                UPDATE message_deliveries SET status = 'resolved'
                WHERE event_id = ? AND session_id = ? AND purpose = ? AND status = 'blocked'
            """, work_key)
            if self.runtime is not None:
                self.runtime.recovery.resolve_wait(*work_key)
            self._deliver(answer, (question["session_id"],), "clarification.resume")

    def _correct_answer(self, source, question, correction, members):
        self.db.execute("INSERT INTO clarification_corrections VALUES (?, ?)",
                        (correction["message_id"], question["question_id"]))
        if question["closed_at"] is not None or (
            self.goal_lifecycle is not None and self.goal_lifecycle.question_scope_ended(
                source["team_id"], question["question_id"],
            )
        ):
            return
        readers = self.db.execute("""
            SELECT DISTINCT sender_id FROM team_messages
            WHERE team_id = ? AND (reply_to = ? OR reply_to IN (
                SELECT message_id FROM clarification_corrections WHERE question_id = ?
            ))
        """, (source["team_id"], question["answer_message_id"], question["question_id"]))
        targets = {question["asker_id"]}
        if source["recipient_id"] is None:
            targets.update(row["sender_id"] for row in readers)
        still_blocked = self.db.execute("""
            SELECT 1 FROM human_questions q JOIN message_deliveries work
                ON work.event_id = q.work_event_id AND work.session_id = q.session_id
                AND work.purpose = q.work_purpose
            WHERE q.work_event_id = ? AND q.session_id = ? AND q.work_purpose = ?
                AND q.answer_message_id IS NULL AND work.status = 'blocked'
        """, (question["work_event_id"], question["session_id"], question["work_purpose"])).fetchone()
        if still_blocked is not None:
            targets.discard(question["asker_id"])
        self._deliver(correction, (members[target] for target in targets if target in members),
                      "clarification.correction")

    def _message_request(self, team_id, actor, body: MessageInput):
        key = (team_id, actor.id, "send_message", body.request_id)
        mentions = sorted(set(body.mentions))
        digest_body = body.model_dump(exclude={"request_id"})
        if not body.required_inputs:
            digest_body.pop("required_inputs")
        if body.goal_id is None:
            digest_body.pop("goal_id")
        if body.assignment_guidance is None:
            digest_body.pop("assignment_guidance")
        if not body.steer_active:
            digest_body.pop("steer_active")
        return key, self._digest({**digest_body, "mentions": mentions}), mentions

    def message_receipt(self, team_id, actor, body: MessageInput):
        """Confirm an exact send without creating work when its outcome is unknown."""
        self.team(team_id, actor)
        key, digest, _ = self._message_request(team_id, actor, body)
        receipt = self._replay(key, digest)
        if receipt is None:
            return {"message_id": None}
        self._message_for(team_id, actor, receipt["message_id"])
        return {"message_id": receipt["message_id"]}

    def send_message(self, team_id, actor, body: MessageInput, *, work_turn_id=None):
        key, digest, mentions = self._message_request(team_id, actor, body)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            team = self.team(team_id, actor)
            replay = self._replay(key, digest)
            if replay is not None:
                self._message_for(team_id, actor, replay["message_id"])
                self.private_chat.record_explicit(work_turn_id, actor, replay["message_id"])
                return replay

            members = {member["member_id"]: member["session_id"] for member in team["members"]}
            recipient = body.recipient_id
            source = self._message_for(team_id, actor, body.reply_to) if body.reply_to else None
            if body.goal_id is not None:
                scoped_goal = self.db.execute(
                    "SELECT source_message_id, status FROM team_goals WHERE id = ? AND team_id = ?",
                    (body.goal_id, team_id),
                ).fetchone()
                if scoped_goal is None:
                    raise TeamNotFound("Goal not found")
                self._message_for(team_id, actor, scoped_goal["source_message_id"])
                if scoped_goal["status"] not in {"active", "queued"}:
                    raise TeamConflict("Goal is no longer active")
                if body.kind == "assignment":
                    raise CollaborationInvalid("An original assignment cannot reference a goal")
                source_goal = self.goal_for_message(team_id, source["id"]) if source else None
                if source_goal is not None and source_goal != body.goal_id:
                    raise CollaborationInvalid("The reply and message goal must refer to the same goal")
            question = decision = None
            if source and actor.is_operator:
                question = self.db.execute("SELECT * FROM human_questions WHERE question_id = ?",
                                           (source["id"],)).fetchone()
                if question is None:
                    decision = self.db.execute("""
                        SELECT * FROM human_questions
                        WHERE answer_message_id = ? OR question_id = (
                            SELECT question_id FROM clarification_corrections WHERE message_id = ?
                        )
                    """, (source["id"], source["id"])).fetchone()
            if question is not None or decision is not None:
                if body.kind != "chat":
                    raise CollaborationInvalid("A clarification answer or correction must be a chat message")
                expected_recipient = (question or decision)["asker_id"] if source["recipient_id"] else None
                if recipient is not None and recipient != expected_recipient:
                    raise CollaborationForbidden("Reply in the same thread as the question or decision")
                recipient = expected_recipient
            if recipient == actor.id or (recipient is not None and recipient not in members and recipient != OPERATOR_ID):
                raise CollaborationInvalid("A private message requires a different team participant. Use a member ID "
                                           "from list_participants, or omit recipient_id for a group message.")
            if any(member_id not in members or member_id == actor.id for member_id in mentions):
                raise CollaborationInvalid("Mentions must identify other formal team members")
            if recipient is not None and (question is not None or decision is not None):
                mentions = [member_id for member_id in mentions if member_id == recipient]
            if recipient is not None and any(member_id != recipient for member_id in mentions):
                raise CollaborationInvalid("A private message may only mention its recipient")

            if source and source["recipient_id"] is not None:
                # Immutable references can only keep or narrow the source audience.
                private_readers = {source["sender_id"], source["recipient_id"]}
                if recipient is None or {actor.id, recipient} != private_readers:
                    raise CollaborationForbidden("This thread cannot include the referenced private message")
            if body.kind in {"assignment", "supplement"} and not actor.is_operator:
                raise CollaborationForbidden("Only the user can submit assignments or supplements")
            if body.kind == "assignment" and (source or recipient not in {None, team["lead_member_id"]}):
                raise CollaborationInvalid("An original assignment must be in the group or a private thread with the Lead")
            if body.assignment_guidance is not None and (not actor.is_operator or body.kind != "assignment"):
                raise CollaborationForbidden("Only the user can provide guidance on an assignment")
            if body.required_inputs and (not actor.is_operator or body.kind != "assignment"):
                raise CollaborationForbidden("Only the user can declare required inputs on an assignment")
            if any(rule.owner_id not in members for rule in body.required_inputs):
                raise CollaborationInvalid("Required input owner must be a formal team member")
            if body.steer_active and (not actor.is_operator or body.kind != "supplement" or recipient is not None):
                raise CollaborationInvalid("Active input is only available for group supplements")
            if body.kind == "supplement" and (not source or source["kind"] != "assignment"):
                raise CollaborationInvalid("A supplement must reference the original assignment")
            if body.kind == "nudge":
                if not actor.is_operator:
                    raise CollaborationForbidden("Only the operator may request a progress update")
                if (not source or source["kind"] != "assignment" or source["sender_id"] != actor.id
                        or recipient != team["lead_member_id"] or mentions):
                    raise CollaborationInvalid("Request progress privately from the Lead about an assignment")
                if not self.db.execute("""SELECT 1 FROM team_goals WHERE source_message_id=?
                        AND team_id=? AND status='active'""", (source["id"], team_id)).fetchone():
                    raise TeamConflict("Goal is no longer active")
            steer_goal = None
            if body.steer_active:
                goal_id = self.goal_for_message(team_id, source["id"])
                if goal_id is not None:
                    status = self.db.execute("SELECT status FROM team_goals WHERE id=? AND team_id=?",
                                             (goal_id, team_id)).fetchone()["status"]
                    if status not in {"active", "queued"}:
                        raise TeamConflict("Goal is no longer active")
                    if status == "active":
                        steer_goal = goal_id
            if body.kind == "correction":
                targets = [recipient] if recipient in members else mentions
                if not source or len(targets) != 1:
                    raise CollaborationInvalid("A correction must reply to a message and identify one formal member")
                correction_goal = self.goal_for_message(team_id, source["id"])
                if correction_goal is None or not self.goal_lifecycle.scope_is_open(correction_goal):
                    raise CollaborationInvalid("A correction must refer to a message in an active goal")

            text, reply_to = self.private_chat.outgoing(work_turn_id, actor, recipient, body.text, body.reply_to)
            receipt = self._create_message(team_id, actor, recipient=recipient, text=text,
                                           kind=body.kind, mentions=mentions, reply_to=reply_to)
            if body.assignment_guidance is not None:
                self.db.execute("INSERT INTO assignment_guidance VALUES (?, ?)",
                                (receipt["message_id"], body.assignment_guidance))
            for rule in body.required_inputs:
                for version_id in set(rule.version_ids):
                    self.db.execute("INSERT OR IGNORE INTO assignment_required_inputs VALUES (?, ?, ?)",
                                    (receipt["message_id"], rule.owner_id, version_id))
            if body.goal_id is not None:
                self.db.execute("INSERT INTO message_goal_scopes VALUES (?, ?)",
                                (receipt["message_id"], body.goal_id))
            if question is not None:
                self._answer_question(team_id, question, receipt)
            elif decision is not None:
                self._correct_answer(source, decision, receipt, members)
            else:
                targets = mentions
                if body.kind == "assignment" and team["lead_member_id"] not in targets:
                    targets = [*targets, team["lead_member_id"]]
                if not targets and body.kind != "progress":
                    if recipient in members:
                        targets = [recipient]
                    elif recipient is None and actor.is_operator:
                        targets = [team["lead_member_id"]]
                purpose = "message.correction" if body.kind == "correction" else "message"
                self._deliver(receipt, (members[target] for target in targets), purpose)
                if body.steer_active:
                    receipt['active_input'] = []
                    for target in targets:
                        session = members[target]
                        queued = bool(steer_goal and getattr(self, 'runtime', None) and
                                      self.runtime.queue_supplement(session, steer_goal, receipt, body.text))
                        if not queued:
                            self.db.execute("INSERT INTO supplement_inputs VALUES (?, ?, '', 'fallback')", (receipt['message_id'], session))
                        receipt['active_input'].append({'member_id': target, 'status': 'queued' if queued else 'fallback'})
            self._save_receipt(key, digest, receipt)
            self.private_chat.record_explicit(work_turn_id, actor, receipt["message_id"])
            return receipt

    def promoted_chat_assignment(self, delivery):
        """Return the replacement assignment for an obsolete Lead chat delivery."""
        if delivery is None or delivery["purpose"] not in {
                "message", "clarification.resume", "clarification.correction"}:
            return None
        actor = self.auth.member(delivery["session_id"])
        if actor is None or self.teams.get(actor.team_id)["lead_member_id"] != actor.id:
            return None
        origin = self.original_delivery(delivery)
        if origin["purpose"] != "message" or origin["session_id"] != actor.session_id:
            return None
        row = self.db.execute("""
            SELECT p.assignment_id FROM assignment_promotions p
            JOIN team_messages source ON source.id=p.source_id
            JOIN team_messages assignment ON assignment.id=p.assignment_id AND assignment.team_id=source.team_id
            WHERE source.id=? AND source.team_id=? AND assignment.seq>?
        """, (origin["message_id"], actor.team_id, delivery["event_id"])).fetchone()
        if row is None:
            return None
        if delivery["purpose"] != "message":
            pinned = self.db.execute("""
                SELECT owner.assignment_id FROM human_questions q
                JOIN question_assignment_owners owner USING(question_id)
                WHERE q.answer_message_id=? OR q.question_id=(
                    SELECT question_id FROM clarification_corrections WHERE message_id=?
                )
            """, (delivery["message_id"], delivery["message_id"])).fetchone()
            if pinned is not None and pinned["assignment_id"] != row["assignment_id"]:
                return None
        return row["assignment_id"]

    def promoted_chat_assignment_for_turn(self, turn_id):
        delivery = self.db.execute("""
            SELECT d.* FROM scheduled_turns s JOIN message_deliveries d USING(event_id,session_id,purpose)
            WHERE s.turn_id=?
        """, (turn_id,)).fetchone()
        return self.promoted_chat_assignment(delivery)

    def deliver_private_chat_reply(self, turn_id, reply):
        """Write a user-visible private reply in the caller's finishing transaction."""
        return self.private_chat.finish(turn_id, reply)

    def _promotable(self, team_id, message_id=None):
        # Question ancestry stops at an assignment or an explicit goal scope.
        rows = self.db.execute(f"""
            {QUESTION_ASSIGNMENTS}
            SELECT m.id FROM team_messages m
            WHERE m.team_id=:team AND m.kind='chat' AND m.sender_id=:operator AND m.recipient_id IS NULL
                AND m.reply_to IS NULL AND (:source IS NULL OR m.id=:source)
                AND NOT EXISTS (SELECT 1 FROM message_goal_scopes s WHERE s.message_id=m.id)
                AND NOT EXISTS (SELECT 1 FROM assignment_promotions p WHERE p.source_id=m.id)
                AND NOT EXISTS (SELECT 1 FROM question_sources s JOIN human_questions q USING(question_id)
                                WHERE s.message_id=m.id
                                AND q.answer_message_id IS NULL AND q.closed_at IS NULL)
            ORDER BY m.seq
        """, {"team": team_id, "question_id": None, "operator": OPERATOR_ID, "source": message_id})
        return [row[0] for row in rows]

    def promote(self, team_id, actor, message_id):
        """Link one new public assignment to an operator's explicit group request."""
        if not actor.is_operator:
            raise CollaborationForbidden("Only the user can promote a message")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            team = self.team(team_id, actor)
            source = self._message_for(team_id, actor, message_id)
            prior = self.db.execute("""SELECT m.id, m.seq FROM assignment_promotions p
                JOIN team_messages m ON m.id=p.assignment_id WHERE p.source_id=? AND m.team_id=?""",
                (message_id, team_id)).fetchone()
            if prior:
                return {"message_id": prior["id"], "event_id": prior["seq"], "seq": prior["seq"]}
            if not self._promotable(team_id, message_id):
                raise TeamConflict("只能将自己的独立群聊消息转为任务，请先回答相关问题。")
            lead = next(m for m in team["members"] if m["member_id"] == team["lead_member_id"])
            receipt = self._create_message(team_id, actor, recipient=None, text=source["text"],
                                           kind="assignment", mentions=[], reply_to=None)
            # Older questions can already have an assignment recorded by the
            # former active-goal fallback. Preserve their attribution when
            # promoting the chat, including the report of an ended goal.
            self.db.execute(f"""
                {QUESTION_ASSIGNMENTS}
                INSERT OR IGNORE INTO question_assignment_owners(question_id, assignment_id)
                SELECT a.question_id, a.assignment_id FROM question_assignments a
                JOIN question_sources s ON s.question_id = a.question_id
                WHERE s.message_id = :source AND a.assignment_id IS NOT NULL
            """, {"team": team_id, "question_id": None, "source": message_id})
            self.db.execute("INSERT INTO assignment_promotions VALUES (?,?)", (message_id, receipt["message_id"]))
            self.mark_execution_limit(receipt["event_id"])
            # The Lead receives the same authorized thread as part of the assignment.
            # Other members and later corrections retain their independent deliveries.
            pending = self.db.execute(f"""
                {QUESTION_ASSIGNMENTS}
                SELECT d.* FROM message_deliveries d
                WHERE d.session_id=:lead AND d.status='pending' AND d.message_id IN (
                    SELECT :source UNION ALL
                    SELECT q.answer_message_id FROM human_questions q JOIN question_assignments a
                        USING(question_id) WHERE a.assignment_id=:assignment UNION ALL
                    SELECT c.message_id FROM clarification_corrections c JOIN question_assignments a
                        USING(question_id) WHERE a.assignment_id=:assignment)
                AND NOT EXISTS (SELECT 1 FROM scheduled_turns s WHERE s.event_id=d.event_id
                    AND s.session_id=d.session_id AND s.purpose=d.purpose)
            """, {"team": team_id, "question_id": None, "lead": lead["session_id"],
                  "source": message_id, "assignment": receipt["message_id"]}).fetchall()
            for delivery in pending:
                if self.promoted_chat_assignment(delivery) == receipt["message_id"]:
                    self.db.execute("""
                        UPDATE message_deliveries SET status='completed'
                        WHERE event_id=? AND session_id=? AND purpose=? AND status='pending'
                    """, (delivery["event_id"], delivery["session_id"], delivery["purpose"]))
            self._deliver(receipt, (lead["session_id"],), "message")
            return receipt

    def _promotion_context(self, actor, assignment_id):
        prior = self.db.execute("SELECT source_id FROM assignment_promotions WHERE assignment_id=?",
                                (assignment_id,)).fetchone()
        if not prior:
            return {}
        source_id = prior[0]
        rows = self.db.execute(f"""
            {QUESTION_ASSIGNMENTS}, prior_questions AS (
                SELECT a.question_id FROM question_assignments a
                JOIN question_sources s ON s.question_id=a.question_id
                WHERE a.assignment_id=:assignment AND s.message_id=:source
            )
            SELECT m.* FROM team_messages m
            WHERE m.team_id=:team AND {READABLE_MESSAGE} AND m.id IN (
                SELECT question_id FROM prior_questions UNION ALL
                SELECT answer_message_id FROM human_questions JOIN prior_questions USING(question_id) UNION ALL
                SELECT c.message_id FROM clarification_corrections c JOIN prior_questions USING(question_id))
            ORDER BY m.seq""", {"team": actor.team_id, "question_id": None, "actor": actor.id,
                                 "source": source_id, "assignment": assignment_id})
        return {"promoted_from": source_id, "prior_clarifications": [_message(m) for m in rows]}

    def pending_deliveries(self, team_id, actor):
        self.team(team_id, actor)
        deliveries = [dict(row) for row in self.db.execute(f"""
            SELECT d.* FROM message_deliveries d JOIN team_messages m ON m.id = d.message_id
            WHERE m.team_id = :team AND d.session_id = :session AND d.status = 'pending' AND {READABLE_MESSAGE}
            ORDER BY d.event_id
        """, {"team": team_id, "session": actor.session_id, "actor": actor.id})]
        for delivery in deliveries:
            self._add_delivery_answers(delivery)
        return deliveries

    def _add_delivery_answers(self, delivery):
        if delivery["purpose"] != "clarification.resume":
            return
        answers = self.db.execute("""
            SELECT q.source_message_id, COALESCE((
                SELECT c.message_id FROM clarification_corrections c
                JOIN team_messages cm ON cm.id = c.message_id
                WHERE c.question_id = q.question_id ORDER BY cm.seq DESC LIMIT 1
            ), q.answer_message_id) AS answer_message_id
            FROM human_questions q JOIN human_questions last
                ON q.work_event_id = last.work_event_id AND q.session_id = last.session_id
                AND q.work_purpose = last.work_purpose
            JOIN team_messages m ON m.id = q.answer_message_id
            WHERE last.answer_message_id = ? AND last.session_id = ? ORDER BY m.seq
        """, (delivery["message_id"], delivery["session_id"])).fetchall()
        if not answers:
            raise CollaborationInvalid("The continuation has no recorded clarification answer")
        delivery["source_message_id"] = answers[0]["source_message_id"]
        delivery["answer_message_ids"] = [row["answer_message_id"] for row in answers]

    def original_delivery(self, delivery):
        while delivery["purpose"] in {"clarification.resume", "clarification.correction", "git.result"}:
            if delivery["purpose"] == "git.result":
                delivery = self.db.execute("""
                    SELECT d.event_id, d.message_id, d.session_id, d.purpose
                    FROM team_messages m JOIN git_actions a ON a.notice_id=m.reply_to AND a.team_id=m.team_id
                    JOIN scheduled_turns s ON s.turn_id=a.turn_id
                    JOIN message_deliveries d USING(event_id,session_id,purpose)
                    WHERE m.id=? AND d.session_id=? AND d.event_id<?
                """, (delivery["message_id"], delivery["session_id"], delivery["event_id"])).fetchone()
                if delivery is None:
                    raise CollaborationInvalid("The Git result has no recorded source delivery")
                continue
            delivery = self.db.execute("""
                SELECT work.event_id, work.message_id, work.session_id, work.purpose
                FROM team_messages message
                LEFT JOIN clarification_corrections correction ON correction.message_id = message.id
                JOIN human_questions q ON q.question_id = CASE
                    WHEN :purpose = 'clarification.correction' THEN correction.question_id
                    ELSE message.reply_to END
                JOIN message_deliveries work ON work.event_id = q.work_event_id
                    AND work.session_id = q.session_id AND work.purpose = q.work_purpose
                WHERE message.id = :message_id AND work.event_id < :event_id AND q.answer_message_id IS NOT NULL
                    AND (:purpose = 'clarification.correction'
                         OR (q.answer_message_id = message.id AND work.session_id = :session_id))
            """, {key: delivery[key] for key in ("message_id", "session_id", "event_id", "purpose")}).fetchone()
            if delivery is None:
                raise CollaborationInvalid("The clarification has no recorded source delivery")
        return delivery

    def fork_message_for_delivery(self, delivery):
        delivery = self.original_delivery(delivery)
        if delivery["purpose"] == "fork.message":
            return delivery["message_id"]

    def _proposal_input(self, delivery, actor):
        # The ordinary notice uses a private message. A repaired delivery is
        # linked to its proposal event but reuses the original assignment.
        message = self.get_message(actor.team_id, actor, delivery["message_id"])
        if message["kind"] == "assignment":
            event, record = self.delegation._event_record(actor.team_id, delivery["event_id"])
            if not record or not event.startswith("proposal.") or record["source_message_id"] != message["id"]:
                raise CollaborationInvalid("Proposal no longer belongs to this assignment")
            return self.delegation.proposal_context(actor, record)
        context = self.delegation.execution_context(message["id"], actor)
        if not context or not context.get("proposal"):
            raise CollaborationInvalid("Proposal is no longer available for this participant")
        return context

    def restore_conversation(self, delivery, actor, payload):
        """Reconstruct authority from durable deliveries for pre-upgrade checkpoints."""
        if not actor or delivery["purpose"] not in ("message", "clarification.resume",
                                                     "clarification.correction", "git.result"):
            return payload
        message = self.get_message(actor.team_id, actor, delivery["message_id"])
        if not payload.get("private_chat") and self.private_chat.is_user_chat(delivery, message, actor):
            return self.execution_input(dict(delivery), actor)
        if delivery["purpose"] != "message" and not payload.get("work_purpose"):
            origin = self.original_delivery(delivery)
            if (origin["purpose"] == "delegation.proposal" and origin["session_id"] == actor.session_id
                    and delivery["purpose"] != "clarification.correction"):
                return self.execution_input(dict(delivery), actor)
            if origin["purpose"] == "message" and origin["session_id"] == actor.session_id:
                source = self.get_message(actor.team_id, actor, origin["message_id"])
                if source["kind"] in {"chat", "nudge", "progress", "assignment"}:
                    return {**payload, "source_message": source}
        return payload

    def execution_input(self, delivery, actor):
        if delivery["session_id"] != actor.session_id:
            raise CollaborationForbidden("Work belongs to another session")
        message = self.get_message(actor.team_id, actor, delivery["message_id"])
        self._add_delivery_answers(delivery)
        payload = {"delivery": delivery, "message": message}
        if self.private_chat.is_user_chat(delivery, message, actor):
            payload["private_chat"] = True
            payload["prior_private_messages"] = self.private_chat.prior_messages(message, actor)
            payload["visible_work"] = self.private_chat.visible_work(actor)
            if message["kind"] == "nudge":
                payload["request_status"] = self.activity(actor.team_id).get("workflow", {}).get(message["reply_to"], {})
        if delivery["purpose"] == "task.delivery_requested" and self.delivery_requests is not None:
            payload["candidate_delivery"] = self.delivery_requests.context(message["id"], actor, include_checks=True)
        if message["kind"] == "assignment" and message["sender_id"] == OPERATOR_ID:
            payload.update(self._promotion_context(actor, message["id"]))
            guidance = self.db.execute("""
                SELECT g.guidance FROM assignment_guidance g JOIN message_deliveries d ON d.message_id = g.message_id
                WHERE d.message_id = ? AND d.session_id = ? AND d.event_id = ? AND d.purpose = ?
            """, (message["id"], actor.session_id, delivery["event_id"], delivery["purpose"])).fetchone()
            if guidance is not None:
                payload["assignment_guidance"] = guidance["guidance"]
        goal_id = self.goal_for_message(actor.team_id, message["id"])
        if goal_id is not None:
            payload["goal_id"] = goal_id
        if delivery["purpose"] == "clarification.resume":
            payload["source_message"] = self.get_message(actor.team_id, actor, delivery["source_message_id"])
            payload["answers"] = [self.get_message(actor.team_id, actor, answer_id)
                                  for answer_id in delivery["answer_message_ids"]]
        if delivery["purpose"] in {"clarification.resume", "clarification.correction", "git.result"}:
            origin = self.original_delivery(delivery)
            if origin["session_id"] == actor.session_id and origin["purpose"] in ("message", "goal.active"):
                # Approval notices and corrected answers can change message kind,
                # but must never turn a chat or nudge into an implementation.
                brief = self.get_message(actor.team_id, actor, origin["message_id"])
                if brief["kind"] in {"chat", "progress", "nudge"}:
                    payload["source_message"] = brief
                if brief["kind"] == "assignment" and brief["sender_id"] == OPERATOR_ID:
                    payload["source_message"] = brief
                    payload.update(self._promotion_context(actor, brief["id"]))
                    if origin["purpose"] == "goal.active":
                        payload["work_purpose"] = "goal.active"
            if delivery["purpose"] == "clarification.correction":
                # Other readers of a public correction don't inherit the asker's formal job.
                return payload
            if origin["purpose"] in {"goal.plan", "delegation.proposal"}:
                payload["work_message_id"] = origin["message_id"]
                payload["work_event_id"] = origin["event_id"]
                payload["work_purpose"] = origin["purpose"]
                if origin["purpose"] == "delegation.proposal":
                    payload.update(self._proposal_input(origin, actor))
            if delivery["purpose"] == "clarification.resume" and origin["purpose"] in ("goal.close_ready", "task.approved"):
                # The answer is the new message. Only a fresh approval digest
                # can turn it back into a close decision.
                payload["work_message_id"] = origin["message_id"]
                payload["work_purpose"] = "goal.close_ready"
                if origin["purpose"] == "task.approved":
                    context = self.delegation.execution_context(origin["message_id"], actor) or {}
                    if not context.get("goal_close_ready"):
                        payload["work_purpose"] = "task.approved"
                        payload.update(context)
            if origin["purpose"] in (*OWNER_DELIVERIES, "task.submitted", "task.needs_recheck", "task.replan") and self.delegation is not None:
                payload["work_purpose"] = origin["purpose"]
                payload["work_message_id"] = origin["message_id"]
                context = self.delegation.execution_context(origin["message_id"], actor) or {}
                if origin["purpose"] == "task.submitted":
                    payload["review_delivery_message_id"] = origin["message_id"]
                if context.get("review_request") or context.get("recheck") or origin["purpose"] in (*OWNER_DELIVERIES, "task.replan"):
                    payload.update(context)
        elif delivery["purpose"] == "message.correction":
            payload["source_message"] = self.get_message(actor.team_id, actor, message["reply_to"])
        if delivery["purpose"] == "delegation.proposal":
            payload.update(self._proposal_input(delivery, actor))
        elif self.delegation is not None:
            context = self.delegation.execution_context(message["id"], actor)
            if context is not None:
                payload.update(context)
        return payload

    def goal_for_message(self, team_id, message_id):
        """Resolve persisted goal scope, including assignment and delegation threads."""
        goal_id, _ = self.goal_scope_for_message(team_id, message_id)
        return goal_id

    def goal_scope_for_message(self, team_id, message_id):
        if self.goal_lifecycle is None:
            return None, None
        for goal in self.db.execute(
            "SELECT id, source_message_id FROM team_goals WHERE team_id = ? ORDER BY seq", (team_id,),
        ):
            scope = self.goal_lifecycle._scope_objects(team_id, goal["id"], goal["source_message_id"])
            if message_id in scope["message_ids"]:
                return goal["id"], set(scope["message_ids"])
        return None, None

    def register_goal(self, team_id, actor, body: GoalInput):
        key = (team_id, actor.id, "register_goal", body.request_id)
        digest_payload = {"source_message_id": body.source_message_id}
        if body.prerequisite_goal_ids:
            digest_payload["prerequisite_goal_ids"] = sorted(set(body.prerequisite_goal_ids))
        digest = self._digest(digest_payload)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            team = self.team(team_id, actor)
            source = self._message_for(team_id, actor, body.source_message_id)
            if actor.id != team["lead_member_id"]:
                raise CollaborationForbidden("Only the Lead can register a goal")
            if source["sender_id"] != OPERATOR_ID or source["kind"] != "assignment":
                raise CollaborationInvalid("A goal requires an original user assignment")
            replay = self._replay(key, digest)
            if replay is not None:
                return replay
            row = self.db.execute("""
                SELECT id AS goal_id, seq AS event_id, status, revision FROM team_goals WHERE source_message_id = ?
            """, (source["id"],)).fetchone()
            if row:
                receipt = dict(row)
            else:
                terminal = (self.goal_lifecycle.terminal_for_source(team_id, source["id"])
                            if self.goal_lifecycle is not None else None)
                if terminal is not None:
                    raise TeamConflict("The original assignment was terminated before registration")
                prerequisites = (self.goal_lifecycle.validate_prerequisites(
                    team_id, actor, body.prerequisite_goal_ids,
                ) if self.goal_lifecycle is not None else list(dict.fromkeys(body.prerequisite_goal_ids)))
                active = self.db.execute("SELECT 1 FROM team_goals WHERE team_id = ? AND status = 'active'",
                                         (team_id,)).fetchone()
                prerequisites_ready = all(
                    self.db.execute("SELECT status FROM team_goals WHERE id = ?", (goal_id,)).fetchone()["status"]
                    == "completed"
                    for goal_id in prerequisites
                )
                earlier_eligible = (not active and self.goal_lifecycle is not None
                                    and self.goal_lifecycle.next_eligible_queued_goal(team_id) is not None)
                status = "queued" if active or earlier_eligible or not prerequisites_ready else "active"
                goal_id = uuid4().hex
                seq = self._event(team_id, "goal.registered", goal_id)
                self.db.execute("""
                    INSERT INTO team_goals(id, team_id, source_message_id, status, revision, seq, created_at)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                """, (goal_id, team_id, source["id"], status, seq, _now()))
                if self.goal_lifecycle is not None:
                    self.goal_lifecycle.initialize_goal(team_id, goal_id, actor.id)
                    self.goal_lifecycle.store_prerequisites(goal_id, prerequisites)
                receipt = {"goal_id": goal_id, "event_id": seq, "status": status, "revision": 1}
            self._save_receipt(key, digest, receipt)
            return receipt

    def _head(self, team_id):
        return self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM collaboration_events WHERE team_id = ?",
                               (team_id,)).fetchone()[0]

    def cursor(self, team_id, actor, seq, *, scope=""):
        data = f"{team_id}:{actor.id}:{seq}{scope}".encode("utf-8")
        signature = hmac.digest(self.auth.cursor_key, data, "sha256").hex()
        return f"{seq}.{signature}"

    def resume_position(self, team_id, actor, token, *, scope=""):
        self.team(team_id, actor)
        if not token or len(token) > 84 or not token.isascii():
            return None
        try:
            seq = int(token.partition(".")[0])
        except ValueError:
            return None
        if seq < 0 or not hmac.compare_digest(self.cursor(team_id, actor, seq, scope=scope), token):
            return None
        lower = self.db.execute("""
            SELECT seq FROM collaboration_events WHERE team_id = ? ORDER BY seq DESC LIMIT 1 OFFSET ?
        """, (team_id, CURSOR_WINDOW)).fetchone()
        if seq > self._head(team_id) or (lower and seq < lower["seq"]):
            return None
        return seq

    def _supplement_status(self, team, message_id):
        by_session = {m['session_id']: m['member_id'] for m in team['members']}
        rows = self.db.execute("""SELECT i.session_id, i.status, t.status AS turn_status,
                    d.status AS delivery_status FROM supplement_inputs i
                    LEFT JOIN turns t ON t.id=i.turn_id JOIN message_deliveries d
                    ON d.message_id=i.message_id AND d.session_id=i.session_id AND d.purpose='message'
                    WHERE i.message_id=?""", (message_id,))
        result = []
        for row in rows:
            status = row['status']
            if status != 'applied' and row['delivery_status'] == 'cancelled':
                status = 'cancelled'
            elif status == 'queued' and (row['turn_status'] not in {'running', 'recoverable'}
                                         or row['delivery_status'] != 'pending'):
                status = 'fallback'
            if row['session_id'] in by_session:
                result.append({'member_id': by_session[row['session_id']], 'status': status})
        return result

    def _annotate_notices(self, team_id, messages):
        """Mark only public delegation notices, never infer a system event from text."""
        if not self.delegation:
            return
        visible = {m["id"]: m for m in messages if m["kind"] == "progress" and m["recipient_id"] is None}
        if not visible:
            return
        rows = self.db.execute("""SELECT n.message_id, e.type FROM json_each(?) ids
            JOIN delegation_notifications n ON n.message_id=ids.value
            JOIN collaboration_events e ON e.seq=n.event_id AND e.team_id=?
            WHERE e.type IN ('task.assigned','task.updated','task.ready')""",
            (json.dumps(list(visible)), team_id))
        for message_id, kind in rows:
            visible[message_id]["notice_kind"] = kind

    def snapshot(self, team_id, actor):
        parameters = {"team": team_id, "actor": actor.id}
        with self.db:
            self.db.execute("BEGIN")
            team = self.team(team_id, actor)
            messages = [_message(row) for row in self.db.execute(f"""
                SELECT m.* FROM team_messages m WHERE m.team_id = :team AND {READABLE_MESSAGE} ORDER BY m.seq
            """, parameters)]
            self._annotate_notices(team_id, messages)
            for message in messages:
                if message['kind'] == 'supplement':
                    active_input = self._supplement_status(team, message['id'])
                    if active_input:
                        message['active_input'] = active_input
            goals = [dict(row) for row in self.db.execute(f"""
                SELECT g.* FROM team_goals g JOIN team_messages m ON m.id = g.source_message_id
                WHERE g.team_id = :team AND {READABLE_MESSAGE} ORDER BY g.seq
            """, parameters)]
            if self.goal_lifecycle is not None:
                goals = [self.goal_lifecycle.enrich_goal(team_id, actor, goal) for goal in goals]
            questions = [dict(row) for row in self.db.execute(f"""
                SELECT {QUESTION_FIELDS} FROM human_questions q JOIN team_messages m ON m.id = q.question_id
                WHERE m.team_id = :team AND {READABLE_MESSAGE} ORDER BY m.seq
            """, parameters)]
            delegation = self.delegation.snapshot(team_id, actor) if self.delegation is not None else {}
            cursor = self.cursor(team_id, actor, self._head(team_id))
        return {"team_id": team_id, "actor_id": actor.id, "lead_id": team["lead_member_id"], "cursor": cursor,
                "participants": self.participants(team), "messages": messages, "goals": goals,
                "questions": questions, **delegation}

    def events(self, team_id, actor, after):
        self.team(team_id, actor)
        rows = self.db.execute(f"""
            WITH batch AS (
                SELECT seq, type, object_id FROM collaboration_events
                WHERE team_id = :team AND seq > :after ORDER BY seq LIMIT :limit
            )
            SELECT e.seq AS event_seq, e.type, m.*, g.id AS goal_id, g.status AS goal_status,
                   g.revision AS goal_revision, g.created_at AS goal_created_at, {QUESTION_FIELDS}
            FROM batch e
            LEFT JOIN team_goals g ON e.type LIKE 'goal.%' AND g.id = e.object_id
            LEFT JOIN team_messages m ON m.id = COALESCE(g.source_message_id, e.object_id) AND {READABLE_MESSAGE}
            LEFT JOIN human_questions q ON q.question_id = m.id OR q.answer_message_id = m.id
            ORDER BY e.seq
        """, {"team": team_id, "after": after, "actor": actor.id, "limit": EVENT_BATCH_SIZE}).fetchall()
        visible = []
        for row in rows:
            if row["type"] == "goal.preview_published" and not actor.is_operator:
                continue
            if row["id"] is None:
                if self.delivery_requests is not None:
                    payload = self.delivery_requests.event(team_id, actor, row["type"], row["event_seq"])
                    if payload is not None:
                        event_name = "delivery.updated" if row["type"].startswith("task.") else row["type"]
                        visible.append((event_name, row["event_seq"], {"seq": row["event_seq"], **payload}))
                        continue
                if self.delegation is not None:
                    event_type, seq = row["type"], row["event_seq"]
                    payload = self.delegation.event(team_id, actor, event_type, seq)
                    if payload is not None:
                        visible.append((event_type, seq, {"seq": seq, **payload}))
                continue
            fields = dict(row)
            seq = fields.pop("event_seq")
            event_type = fields.pop("type")
            goal_id = fields.pop("goal_id")
            status = fields.pop("goal_status")
            revision = fields.pop("goal_revision")
            created_at = fields.pop("goal_created_at")
            question = {key: fields.pop(key) for key in
                        ("question_id", "asker_id", "source_message_id", "answer_message_id", "closed_at")}
            if goal_id is None:
                data = {"seq": seq, "message": _message(fields)}
                if fields['kind'] == 'supplement':
                    active_input = self._supplement_status(self.team(team_id, actor), fields['id'])
                    if active_input:
                        data['message']['active_input'] = active_input
                if question["question_id"] is not None:
                    if event_type == "message.created" and question["question_id"] == fields["id"]:
                        question["answer_message_id"] = None
                    data["question"] = question
            else:
                goal = {"id": goal_id, "team_id": team_id, "source_message_id": fields["id"], "status": status,
                        "revision": revision, "created_at": created_at, "seq": seq}
                if self.goal_lifecycle is not None:
                    goal.update(self.goal_lifecycle.enrich_goal(team_id, actor, goal))
                data = {"seq": seq, "goal": goal}
                if event_type in {'goal.completed', 'goal.failed', 'goal.cancelled', 'goal.timed_out'}:
                    team = self.team(team_id, actor)
                    affected = self.db.execute(f"""SELECT m.id FROM team_messages m
                        WHERE m.team_id=:team AND m.reply_to=:source AND m.kind='supplement' AND {READABLE_MESSAGE}
                        AND EXISTS (SELECT 1 FROM supplement_inputs i WHERE i.message_id=m.id)""",
                        {'team': team_id, 'source': fields['id'], 'actor': actor.id}).fetchall()
                    data['supplement_statuses'] = [{'id': r['id'], 'active_input': self._supplement_status(team, r['id'])}
                                                   for r in affected]
            visible.append((event_type, seq, data))
        self._annotate_notices(team_id, (data["message"] for kind, _, data in visible if kind == "message.created"))
        scanned_through = rows[-1]["event_seq"] if rows else after
        return visible, scanned_through, len(rows) == EVENT_BATCH_SIZE

    def tools_for(self, session_id):
        delegation_tools = self.delegation_tools.tools_for(session_id) if self.delegation_tools is not None else []
        if self.auth.member(session_id) is None:
            return delegation_tools
        goal_tools = self.goal_lifecycle.tools_for(session_id) if self.goal_lifecycle is not None else []
        return delegation_tools + goal_tools + [{"type": "function", "function": {
            "name": name, "description": description, "parameters": schema.model_json_schema(),
        }} for name, (schema, description) in TOOLS.items()]

    def execute_tool(self, session_id, name, raw_arguments, *, work_message_id=None, close_call=None,
                     on_task_result=None, work_turn_id=None):
        if self.delegation_tools is not None and self.delegation_tools.handles(name):
            return self.delegation_tools.execute(session_id, name, raw_arguments, on_task_result=on_task_result)
        if self.goal_lifecycle is not None and self.goal_lifecycle.handles(name):
            return self.goal_lifecycle.execute(session_id, name, raw_arguments, close_call=close_call)
        actor = self.auth.member(session_id)
        if actor is None:
            return {"ok": False, "error": "Collaboration tools require a formal member session"}
        try:
            args = TOOLS[name][0].model_validate_json(raw_arguments)
            if name == "send_message":
                if work_message_id is not None and self.goal_lifecycle is not None:
                    goal_id = self.goal_for_message(actor.team_id, work_message_id)
                    if goal_id is not None:
                        if args.goal_id is not None and args.goal_id != goal_id:
                            raise CollaborationInvalid("The message goal must match the current work")
                        args = args.model_copy(update={"goal_id": goal_id})
                result = self.send_message(actor.team_id, actor, MessageInput(**args.model_dump()), work_turn_id=work_turn_id)
            elif name == "register_goal":
                result = self.register_goal(actor.team_id, actor, args)
            elif name == "get_message":
                result = self.get_message(actor.team_id, actor, args.message_id)
                if self.private_chat.source_for_turn(work_turn_id) is not None:
                    self._message_for(actor.team_id, Principal(OPERATOR_ID), args.message_id)
            elif name == "ask_human":
                result = self.ask_human(actor.team_id, actor, args, work_message_id=work_message_id,
                                        work_turn_id=work_turn_id)
            else:
                result = self.participants(self.team(actor.team_id, actor))
            return {"ok": True, "result": result}
        except ValidationError as exc:
            return {"ok": False, "error": "Invalid collaboration tool arguments", "status": 422,
                    "errors": validation_feedback(exc, TOOLS[name][0])}
        except (TeamNotFound, TeamConflict, CollaborationForbidden, CollaborationInvalid) as exc:
            status = {TeamNotFound: 404, TeamConflict: 409, CollaborationForbidden: 403, CollaborationInvalid: 422}
            return {"ok": False, "error": str(exc), "status": status[type(exc)]}

    def handles(self, name):
        return (name in TOOLS or (self.delegation_tools is not None and self.delegation_tools.handles(name))
                or (self.goal_lifecycle is not None and self.goal_lifecycle.handles(name)))


TOOLS = {
    "list_participants": (Command, "List the participant IDs and names in your team."),
    "get_message": (ReadMessageInput, "Read a visible message by ID."),
    "send_message": (MemberMessageInput, "Send a team chat or progress update. Omit recipient_id for group visibility; "
                     "use mentions to point it at specific members. Set recipient_id for a private message. "
                     "Use correction with reply_to and one formal recipient when a verified correction changes "
                     "that member's active work."),
    "register_goal": (GoalInput, "As Lead, register the user's original assignment by message ID."),
    "ask_human": (QuestionInput, "Ask the user a blocking question about a message delivered to your session. "
                  "Pass its message ID. This pauses the turn until a quoted reply makes that work ready again."),
}
