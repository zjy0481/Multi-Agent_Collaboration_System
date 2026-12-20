"""Durable handoff of an exhausted checkpoint, within the scheduler transaction."""

import json
import time

from .collaboration import CollaborationForbidden, CollaborationInvalid
from .focus import parse_plan
from .progress import stage
from .teams import TeamConflict, TeamNotFound


MAX_HANDOFFS_PER_ACTION = 2
MAX_HANDOFFS_PER_TASK = 6
HANDOFF_CLAIM_LIMIT = 300
FAILURE_GRACE = 90


class Handoffs:
    def __init__(self, recovery):
        self.recovery = recovery
        self.db = recovery.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS work_handoffs (
                turn_id TEXT NOT NULL REFERENCES turns(id),
                generation INTEGER NOT NULL,
                task_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                stage TEXT NOT NULL,
                failure TEXT NOT NULL,
                notice_id TEXT NOT NULL UNIQUE,
                lead_session TEXT NOT NULL,
                outcome TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY(turn_id, generation)
            );
            CREATE INDEX IF NOT EXISTS handoff_task ON work_handoffs(task_id);
            CREATE INDEX IF NOT EXISTS handoff_outcome ON work_handoffs(outcome);
        """)

    def origin(self, payload):
        notice = payload.get("work_message_id") or payload["message"]["id"]
        return self.db.execute("SELECT * FROM work_handoffs WHERE notice_id=?", (notice,)).fetchone()

    def _checkpoint(self, row):
        work = self.recovery.scheduled(row["turn_id"])
        checkpoint = self.recovery.runtime.journal.checkpoint(row["turn_id"])
        if not work or not checkpoint or checkpoint["generation"] != row["generation"]:
            return None
        plan = self.db.execute("SELECT state,reason FROM work_recovery WHERE turn_id=?", (row["turn_id"],)).fetchone()
        if not plan or plan["state"] != "blocked" or plan["reason"] != "handoff":
            return None
        original = json.loads(checkpoint["history"][0]["content"])
        if not self.recovery.current(work, original):
            return None
        return checkpoint

    def current(self, task, actor, payload):
        row = self.origin(payload)
        return bool(row and row["outcome"] == "pending" and row["lead_session"] == actor.session_id
                    and actor.id == self.recovery.collaboration.teams.get(actor.team_id)["lead_member_id"]
                    and (row["task_id"], row["revision"]) == (task["id"], task["revision"])
                    and self._checkpoint(row))

    def issue(self, work, payload, failure):
        """Create both the obligation and its private notice, or neither."""
        task = payload.get("task")
        kind = stage(payload)
        if not task or kind not in {"owner", "review"}:
            return False
        runtime = self.recovery.runtime
        turn_id = work["id"]
        checkpoint = runtime.journal.checkpoint(turn_id)
        generation = checkpoint["generation"]
        existing = self.db.execute("SELECT outcome FROM work_handoffs WHERE turn_id=? AND generation=?",
                                   (turn_id, generation)).fetchone()
        if existing:
            return existing["outcome"] == "pending"
        if (not self.recovery.current(work, payload) or checkpoint["phase"] != "model"
                or self.db.execute("SELECT 1 FROM execution_receipts WHERE turn_id=? AND state='started'",
                                   (turn_id,)).fetchone()):
            return False
        count, total = self.db.execute("""
            SELECT COUNT(*) FILTER (WHERE r.action_key=original.action_key), COUNT(*)
            FROM work_handoffs h JOIN work_recovery r ON r.turn_id=h.turn_id
            JOIN work_recovery original ON original.turn_id=? WHERE h.task_id=?
        """, (turn_id, task["id"])).fetchone()
        if count >= MAX_HANDOFFS_PER_ACTION or total >= MAX_HANDOFFS_PER_TASK:
            return False
        chat = self.recovery.collaboration
        team = chat.teams.get(work["team_id"])
        recipient = chat.goal_lifecycle._lead_principal(team)
        actor = chat.auth.member(work["role"])
        delegation = chat.delegation
        live = delegation._task(work["team_id"], task["id"])
        if not actor or not recipient or not delegation._can_read(work["team_id"], recipient, live):
            return False
        event = delegation.results._event(live, delegation.results.status(live), "task.replan")
        notice = delegation._notify(
            work["team_id"], actor, event, recipient=recipient.id, targets=[recipient.session_id],
            text="当前工作尚未交付，请检查中断原因，安排继续执行或调整任务。",
            mentions=[], purpose="task.replan")
        issued = time.time()
        self.db.execute("""INSERT INTO work_handoffs VALUES (?,?,?,?,?,?,?,?,'pending',?)""",
                        (turn_id, generation, task["id"], task["revision"], kind, failure,
                         notice, recipient.session_id, issued))
        self.recovery._set(turn_id, "blocked", "handoff", next_at=issued + HANDOFF_CLAIM_LIMIT)
        return True

    def can_resume(self, row, checkpoint):
        return bool(checkpoint and checkpoint["phase"] == "model"
                    and not self.db.execute("SELECT 1 FROM execution_receipts WHERE turn_id=? AND state='started'",
                                            (row["turn_id"],)).fetchone())

    def describe(self, row):
        result = {"stage": row["stage"], "cause": row["failure"],
                  "can_resume": self.can_resume(row, self._checkpoint(row))}
        if row["failure"] == "review.blocked":
            event = self.db.execute("""
                SELECT payload FROM events WHERE turn_id=? AND type='review.blocked'
                AND json_extract(payload,'$.generation')=? ORDER BY seq DESC LIMIT 1
            """, (row["turn_id"], row["generation"])).fetchone()
            if event:
                # Never forward private review notes, command output or test logs.
                result["review"] = json.loads(event[0])["blocker"]
        return result

    def resume(self, role, turn, arguments, record):
        """Only the authenticated Lead can resume this exact obligation."""
        invalid = {"ok": False, "error": "This delivery cannot resume that checkpoint."}
        try:
            args = json.loads(arguments)
        except (TypeError, ValueError):
            args = None
        plan = parse_plan(args)
        if not plan:
            return {"ok": False, "error": "Provide next_step. Each supplied field must contain 1-500 characters."}
        runtime = self.recovery.runtime
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            work = self.recovery.scheduled(turn.id)
            if (not work or work["role"] != role or work["delivery_status"] != "running"
                    or not runtime.journal.current(turn.id, turn.generation)):
                return invalid
            payload = json.loads(runtime.journal.checkpoint(turn.id)["history"][0]["content"])
            if payload.get("work_purpose", work["purpose"]) != "task.replan" or not self.recovery.current(work, payload):
                return invalid
            row = self.origin(payload)
            checkpoint = self._checkpoint(row)
            if not self.can_resume(row, checkpoint):
                return invalid
            origin = row["turn_id"]
            checkpoint["history"].append({"role": "user", "content": json.dumps({
                "type": "lead_next_step", **plan,
                "constraint": "Keep existing terms and permissions. Reuse completed receipts.",
            }, ensure_ascii=False)})
            runtime._event(origin, "work.directed", step=checkpoint["step"])
            runtime.journal.advance(origin, row["generation"], checkpoint["step"], "model", checkpoint["history"])
            self.db.execute("UPDATE work_handoffs SET outcome='resumed' WHERE notice_id=?", (row["notice_id"],))
            self.recovery.continue_checkpoint(origin, "directed")
            receipt = {"task_id": row["task_id"], "revision": row["revision"], "status": "queued"}
            record(receipt)
            return {"ok": True, "result": receipt}

    def proposed_revision(self, row):
        """An open draft cannot keep a failed obligation alive after a required party stalls."""
        proposals = self.db.execute("""SELECT p.id, p.current_version FROM delegation_proposals p JOIN delegation_versions v
                ON v.proposal_id=p.id AND v.version=p.current_version
                WHERE p.task_id=? AND json_extract(v.data,'$.base_revision')=?
                    AND json_extract(v.data,'$.status')='open'""", (row["task_id"], row["revision"]))
        for proposal, version in proposals:
            exhausted = self.db.execute("""SELECT turn_id FROM work_recovery
                WHERE state='blocked' AND reason='exhausted'
                AND json_extract(action_key,'$[1]') IN ('confirm','dispatch')
                AND json_extract(action_key,'$[2]')=? AND json_extract(action_key,'$[3]')=?""",
                (proposal, version))
            for (turn_id,) in exhausted:
                work = self.recovery.scheduled(turn_id)
                checkpoint = self.recovery.runtime.journal.checkpoint(turn_id)
                if work and checkpoint and self.recovery._unfinished(work, json.loads(checkpoint["history"][0]["content"])):
                    break
            else:
                return True
        return False

    def fail(self, turn_id, row=None, *, allow_context_wait=True):
        # Keep the origin pending while the Lead's own decision is blocked.
        # Marking it failed first would invalidate the Lead's checkpoint.
        if allow_context_wait and self.recovery.runtime.environment.hold_context(turn_id):
            return
        if row and row["outcome"] == "pending":
            self.db.execute("UPDATE work_handoffs SET outcome='failed' WHERE notice_id=?", (row["notice_id"],))
            if allow_context_wait and self.recovery.runtime.environment.hold_context(row["turn_id"]):
                self.recovery._set(turn_id, "finished", "superseded")
                return
            self.recovery._set(row["turn_id"], "blocked", "exhausted")
        self.recovery._set(turn_id, "blocked", "exhausted")

    def restart_pickup(self, source):
        """A pending handoff must not expire while its goal is paused for the operator."""
        now = time.time()
        self.db.execute("""
            UPDATE work_recovery SET next_at=?
            WHERE source_id=? AND reason='handoff' AND next_at IS NOT NULL
        """, (now + HANDOFF_CLAIM_LIMIT, source))

    def repair(self):
        """Only revisit issued handoffs. Pre-upgrade blocked turns are not replay authority."""
        chat = self.recovery.collaboration
        # A proposed change suspends the old task only while confirmations
        # are still possible. A withdrawal cannot leave a permanent wait.
        for row in self.db.execute("""SELECT h.* FROM work_handoffs h JOIN work_recovery r
                USING (turn_id, generation) WHERE h.outcome='revision' AND r.state='blocked'
                AND r.reason='revision'""").fetchall():
            if self.proposed_revision(row):
                continue
            work = self.recovery.scheduled(row["turn_id"])
            checkpoint = self.recovery.runtime.journal.checkpoint(row["turn_id"])
            if work and checkpoint and self.recovery.current(work, json.loads(checkpoint["history"][0]["content"])):
                self.fail(row["turn_id"])
            else:
                self.recovery._set(row["turn_id"], "finished", "superseded")
        for row in self.db.execute("""SELECT h.*, r.next_at AS pickup_deadline
                FROM work_handoffs h JOIN work_recovery r USING(turn_id)
                WHERE h.outcome='pending' AND NOT EXISTS (SELECT 1 FROM goal_budget_pauses b
                    WHERE b.source_id=r.source_id AND b.decision IS NULL)""").fetchall():
            try:
                actor = chat.auth.member(row["lead_session"])
                if actor and self._checkpoint(row):
                    task = chat.delegation._visible_task(actor.team_id, actor, row["task_id"])
                    if self.current(task, actor, {"message": {"id": row["notice_id"]}}):
                        message = chat.get_message(actor.team_id, actor, row["notice_id"])
                        if (row["pickup_deadline"] is not None and time.time() >= row["pickup_deadline"]
                                and not self.db.execute("""SELECT 1 FROM scheduled_turns
                                    WHERE event_id=? AND session_id=? AND purpose='task.replan'""",
                                    (message["seq"], actor.session_id)).fetchone()):
                            self.db.execute("""UPDATE message_deliveries SET status='cancelled'
                                WHERE message_id=? AND purpose='task.replan' AND status='pending'""", (row["notice_id"],))
                            self.db.execute("UPDATE work_handoffs SET outcome='failed' WHERE notice_id=?", (row["notice_id"],))
                            self.fail(row["turn_id"])
                            continue
                        self.db.execute("""INSERT OR IGNORE INTO message_deliveries
                            (event_id, message_id, session_id, purpose) VALUES (?,?,?,'task.replan')""",
                            (message["seq"], row["notice_id"], actor.session_id))
                        continue
            except (CollaborationForbidden, CollaborationInvalid, TeamNotFound):
                pass
            self.db.execute("UPDATE work_handoffs SET outcome='superseded' WHERE notice_id=?", (row["notice_id"],))
            if self._checkpoint(row):
                self.fail(row["turn_id"])

    def _still_exhausted(self, candidate):
        """Recheck the same failed obligation under the goal's terminal write lock."""
        source, turn_id = candidate["source_id"], candidate["turn_id"]
        if self.recovery.runtime.model_limits.paused(self.db, source):
            return False
        if not self.db.execute("""SELECT 1 FROM work_recovery
                WHERE turn_id=? AND generation=? AND state='blocked' AND reason='exhausted'
                AND updated_at<=?""", (turn_id, candidate["generation"], time.time() - FAILURE_GRACE)).fetchone():
            return False
        work = self.recovery.scheduled(turn_id)
        cp = self.recovery.runtime.journal.checkpoint(turn_id)
        if not work or not cp or cp["generation"] != candidate["generation"]:
            return False
        payload = json.loads(cp["history"][0]["content"])
        if not self.recovery._unfinished(work, payload):
            self.recovery._set(turn_id, "finished", "superseded")
            return False
        if self.db.execute("""SELECT 1 FROM work_recovery WHERE source_id=?
                AND (state NOT IN ('finished','blocked') OR reason IN ('uncertain','handoff','revision'))""",
                (source,)).fetchone():
            return False
        return self.no_pending_work(candidate["team_id"], candidate["goal_id"], source)

    def no_pending_work(self, team_id, goal_id, source, *, except_event=None):
        """Shared scope guard for terminal failure and unattended coordination."""
        scope = self.recovery.collaboration.goal_lifecycle._scope_objects(team_id, goal_id, source)
        if any(not q["closed_at"] and not q["answer_message_id"] for q in scope["questions"]):
            return False
        if scope["assistant_ids"] and self.db.execute("""SELECT 1 FROM assistant_jobs
                WHERE session_id IN (SELECT value FROM json_each(?))
                AND status IN ('pending','running','recoverable','needs_reconciliation')""",
                (json.dumps(scope["assistant_ids"]),)).fetchone():
            return False
        # Do not end the goal under independent work, pending human decisions or
        # an uncertain external effect. New proposals receive their own deliveries.
        if self.db.execute("""SELECT 1 FROM message_deliveries d
                LEFT JOIN scheduled_turns s USING(event_id,session_id,purpose)
                LEFT JOIN work_recovery r ON r.turn_id=s.turn_id
                WHERE d.message_id IN (SELECT value FROM json_each(?))
                AND d.event_id IS NOT ?
                AND d.status IN ('pending','running','waiting_human','waiting_approval','needs_reconciliation')
                AND (r.state IS NULL OR r.state!='finished')""",
                (json.dumps(scope["message_ids"]), except_event)).fetchone():
            return False
        if self.recovery.runtime.git_approvals is not None and self.db.execute("""
                SELECT 1 FROM git_actions a JOIN work_recovery r USING(turn_id)
                WHERE r.source_id=? AND a.status IN ('awaiting_approval','approved','executing','pending_verification')""",
                (source,)).fetchone():
            return False
        return True

    def expire(self):
        """Use the existing host-failure path so frozen counts and queued goals stay consistent."""
        if self.db.in_transaction or not self.recovery.collaboration:
            return
        lifecycle = self.recovery.collaboration.goal_lifecycle
        for row in self.db.execute("""SELECT r.*, g.id AS goal_id, m.team_id, g.revision
                FROM work_recovery r JOIN team_messages m ON m.id=r.source_id
                LEFT JOIN team_goals g ON g.source_message_id=r.source_id AND g.team_id=m.team_id
                WHERE r.state='blocked' AND r.reason='exhausted' AND r.updated_at<=?
                AND (g.status='active' OR (g.status='queued' AND json_extract(r.action_key,'$[1]')='activate')
                     OR (g.id IS NULL AND m.kind='assignment' AND json_extract(r.action_key,'$[1]')='assignment'))
                AND json_extract(r.action_key,'$[1]')!='replan'""", (time.time() - FAILURE_GRACE,)).fetchall():
            try:
                lifecycle._host_terminal(
                    row["team_id"], row["goal_id"], row["revision"], "failed",
                    f"exhausted:{row['turn_id']}:{row['generation']}",
                    "任务仍未交付，复查后没有可继续执行的安排。运行记录和已有成果可在工作台查看。",
                    [f"执行记录 {row['turn_id']}，检查点代次 {row['generation']}，已无可执行的后续安排。"],
                    guard=lambda: self._still_exhausted(row),
                    unregistered_source=row["source_id"] if row["goal_id"] is None else None)
            except TeamConflict:
                continue
