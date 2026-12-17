"""Persistent chat, clarification, wake-up deliveries and initial goal registration."""

from datetime import datetime, timezone
import hashlib
import hmac
import json
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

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
    kind: Literal["chat", "progress", "assignment", "supplement", "correction"] = "chat"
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
QUESTION_FIELDS = "q.question_id, q.asker_id, q.source_message_id, q.answer_message_id"
# An explicit assignment thread takes precedence over the active-goal fallback
# stored when an agent asked the question.
QUESTION_ASSIGNMENTS = """
    WITH RECURSIVE question_sources(question_id, goal_id, message_id, reply_to, kind) AS (
        SELECT q.question_id, q.goal_id, source.id, source.reply_to, source.kind
        FROM human_questions q JOIN team_messages source ON source.id = q.source_message_id
        WHERE source.team_id = :team AND (:question_id IS NULL OR q.question_id = :question_id)
        UNION ALL
        SELECT s.question_id, s.goal_id, parent.id, parent.reply_to, parent.kind
        FROM question_sources s JOIN team_messages parent ON parent.id = s.reply_to
        WHERE s.kind <> 'assignment' AND parent.team_id = :team
    ), question_assignments(question_id, assignment_id) AS (
        SELECT s.question_id, CASE WHEN s.kind = 'assignment' THEN s.message_id ELSE g.source_message_id END
        FROM question_sources s LEFT JOIN team_goals g ON g.id = s.goal_id AND g.team_id = :team
        WHERE s.kind = 'assignment' OR s.reply_to IS NULL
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
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS collaboration_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                team_id TEXT NOT NULL REFERENCES teams(team_id),
                type TEXT NOT NULL,
                object_id TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS collaboration_events_team ON collaboration_events(team_id, seq);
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
            CREATE INDEX IF NOT EXISTS human_questions_work
                ON human_questions(work_event_id, session_id, work_purpose, answer_message_id);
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
        return {"version": team["contract"]["version"], "members": members, "assignments": assignments}

    def _event(self, team_id, event_type, object_id):
        return self.db.execute(
            "INSERT INTO collaboration_events(team_id, type, object_id) VALUES (?, ?, ?)",
            (team_id, event_type, object_id),
        ).lastrowid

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

    def ask_human(self, team_id, actor, body: QuestionInput, *, work_message_id=None):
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
            if work_id != source["id"]:
                context = self.delegation.execution_context(work_id, actor) if self.delegation else None
                task = (context or {}).get("task") or {}
                if (not (context or {}).get("review_request") or task.get("source_message_id") != source["id"]
                        or source["kind"] != "assignment" or source["sender_id"] != OPERATOR_ID):
                    raise CollaborationInvalid("The question must reference the current review's original assignment")
                self._message_for(team_id, Principal(OPERATOR_ID), source["id"])
            work = self.db.execute("""
                SELECT event_id, purpose FROM message_deliveries
                WHERE message_id = ? AND session_id = ? AND status IN ('pending', 'running', 'blocked')
            """, (work_id, actor.session_id)).fetchone()
            if work is None:
                raise CollaborationInvalid("The clarification must reference work delivered to this session")
            if work_id != source["id"] and work["purpose"] != "task.submitted":
                raise CollaborationInvalid("The question must reference the current review delivery")

            recipient = OPERATOR_ID if work_id != source["id"] or body.private or source["recipient_id"] else None
            posted = self._create_message(team_id, actor, recipient=recipient, text=body.text,
                                          kind="question", mentions=[], reply_to=source["id"])
            question_id = posted["message_id"]
            work_key = (work["event_id"], actor.session_id, work["purpose"])
            active_goal = self.db.execute("""
                SELECT id FROM team_goals WHERE team_id = ? AND status = 'active'
            """, (team_id,)).fetchone()
            self.db.execute("""
                INSERT INTO human_questions
                    (question_id, asker_id, source_message_id, work_event_id, session_id, work_purpose, goal_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (question_id, actor.id, source["id"], *work_key,
                  active_goal["id"] if active_goal is not None else None))
            self.db.execute("""
                UPDATE message_deliveries SET status = 'blocked'
                WHERE event_id = ? AND session_id = ? AND purpose = ?
            """, work_key)
            question = {"question_id": question_id, "asker_id": actor.id, "source_message_id": source["id"],
                        "answer_message_id": None}
            receipt = {"question": question, "message": self._message_for(team_id, actor, question_id)}
            self._save_receipt(key, digest, receipt)
            return receipt

    def question_waiting(self, question_id):
        return self.db.execute("""
            SELECT 1 FROM human_questions WHERE question_id = ? AND answer_message_id IS NULL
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

    def send_message(self, team_id, actor, body: MessageInput):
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
        digest = self._digest({**digest_body, "mentions": mentions})
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            team = self.team(team_id, actor)
            replay = self._replay(key, digest)
            if replay is not None:
                self._message_for(team_id, actor, replay["message_id"])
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

            receipt = self._create_message(team_id, actor, recipient=recipient, text=body.text,
                                           kind=body.kind, mentions=mentions, reply_to=body.reply_to)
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
            return receipt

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

    def fork_message_for_delivery(self, delivery):
        while delivery["purpose"] in {"clarification.resume", "clarification.correction"}:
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
        if delivery["purpose"] == "fork.message":
            return delivery["message_id"]

    def execution_input(self, delivery, actor):
        if delivery["session_id"] != actor.session_id:
            raise CollaborationForbidden("Work belongs to another session")
        message = self.get_message(actor.team_id, actor, delivery["message_id"])
        self._add_delivery_answers(delivery)
        payload = {"delivery": delivery, "message": message}
        if delivery["purpose"] == "task.delivery_requested" and self.delivery_requests is not None:
            payload["candidate_delivery"] = self.delivery_requests.context(message["id"], actor, include_checks=True)
        if message["kind"] == "assignment" and message["sender_id"] == OPERATOR_ID:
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
            review_work = self.db.execute("""
                SELECT work.message_id FROM human_questions q
                JOIN message_deliveries work ON work.event_id=q.work_event_id
                    AND work.session_id=q.session_id AND work.purpose=q.work_purpose
                WHERE q.answer_message_id=? AND q.session_id=? AND q.work_purpose='task.submitted'
            """, (delivery["message_id"], actor.session_id)).fetchone()
            if review_work and self.delegation is not None:
                payload["review_delivery_message_id"] = review_work["message_id"]
                context = self.delegation.execution_context(review_work["message_id"], actor) or {}
                if context.get("review_request"):
                    payload.update(context)
        elif delivery["purpose"] == "message.correction":
            payload["source_message"] = self.get_message(actor.team_id, actor, message["reply_to"])
        if self.delegation is not None:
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

    def snapshot(self, team_id, actor):
        parameters = {"team": team_id, "actor": actor.id}
        with self.db:
            self.db.execute("BEGIN")
            team = self.team(team_id, actor)
            messages = [_message(row) for row in self.db.execute(f"""
                SELECT m.* FROM team_messages m WHERE m.team_id = :team AND {READABLE_MESSAGE} ORDER BY m.seq
            """, parameters)]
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
                        ("question_id", "asker_id", "source_message_id", "answer_message_id")}
            if goal_id is None:
                data = {"seq": seq, "message": _message(fields)}
                if fields['kind'] == 'supplement':
                    active_input = self._supplement_status(self.team(team_id, actor), fields['id'])
                    if active_input:
                        data['message']['active_input'] = active_input
                if question["question_id"] is not None:
                    if question["question_id"] == fields["id"]:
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

    def execute_tool(self, session_id, name, raw_arguments, *, work_message_id=None, close_call=None):
        if self.delegation_tools is not None and self.delegation_tools.handles(name):
            return self.delegation_tools.execute(session_id, name, raw_arguments)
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
                result = self.send_message(actor.team_id, actor, MessageInput(**args.model_dump()))
            elif name == "register_goal":
                result = self.register_goal(actor.team_id, actor, args)
            elif name == "get_message":
                result = self.get_message(actor.team_id, actor, args.message_id)
            elif name == "ask_human":
                result = self.ask_human(actor.team_id, actor, args, work_message_id=work_message_id)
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
