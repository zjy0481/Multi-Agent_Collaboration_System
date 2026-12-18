"""Rebuild a lost delivery from the current task revision, never from chat text."""

import json

from .collaboration import CollaborationForbidden, CollaborationInvalid
from .local_auth import OPERATOR_ID
from .teams import TeamNotFound


def _recipient(service, task, lead):
    results = service.results
    status = results.status(task)
    terms = task["terms"]
    if status in ("ready", "assigned"):
        return terms["owner_id"], ("task.assigned", "task.updated", "task.ready")
    if status == "returned":
        return terms["owner_id"], ("task.returned",)
    if status == "pending_review":
        return terms["reviewer_id"], ("task.submitted",)
    if status == "needs_recheck":
        action = results.recheck_action(task)
        if action:
            return action[0], ("task.needs_recheck",)
    if status == "accepted":
        return lead, ("task.approved",)
    return None, ()


def _notice(db, task, member, purposes):
    # A single task event may have several private notifications, e.g. the
    # reviewer, dispatcher and Lead. Never substitute one user's private copy.
    return db.execute("""
        SELECT m.seq AS event_id, m.id AS message_id, m.team_id, c.type AS purpose
        FROM collaboration_events c JOIN delegation_events e USING(seq)
        JOIN delegation_notifications n ON n.event_id=e.seq
        JOIN team_messages m ON m.id=n.message_id AND m.team_id=c.team_id
        WHERE c.team_id=? AND c.object_id=? AND json_extract(e.data,'$.revision')=?
            AND c.type IN (SELECT value FROM json_each(?))
            AND (m.recipient_id IS NULL OR m.recipient_id=?)
        ORDER BY e.seq DESC, m.seq DESC LIMIT 1""",
        (task["team_id"], task["id"], task["revision"], json.dumps(purposes), member)).fetchone()


def _restore(recovery, actor, notice):
    db = recovery.db
    key = (notice["event_id"], actor.session_id, notice["purpose"])
    row = db.execute("""
        SELECT d.status, s.turn_id, t.status AS turn_status, w.state
        FROM message_deliveries d LEFT JOIN scheduled_turns s USING (event_id,session_id,purpose)
        LEFT JOIN turns t ON t.id=s.turn_id LEFT JOIN work_recovery w ON w.turn_id=s.turn_id
        WHERE d.event_id=? AND d.session_id=? AND d.purpose=?""", key).fetchone()
    if row and (row["state"] or row["status"] not in ("running", "completed", "failed", "needs_reconciliation")):
        return
    if db.execute("SELECT 1 FROM consumed_notices WHERE event_id=? AND session_id=? AND purpose=?", key).fetchone():
        return
    delivery = dict(notice, session_id=actor.session_id, turn_id=row["turn_id"] if row else None)
    if not delivery["turn_id"]:
        # Validate permissions and business facts before restoring the original key.
        if row and row["status"] not in ("running", "completed"):
            return
        payload = recovery.collaboration.execution_input(delivery, actor)
        if not recovery.prepare(delivery, payload, actor):
            return
        db.execute("""INSERT INTO message_deliveries(event_id,session_id,purpose,message_id)
            VALUES (?,?,?,?) ON CONFLICT(event_id,session_id,purpose) DO UPDATE SET status='pending'""",
            (*key, notice["message_id"]))
        return
    # Pre-upgrade tasks may predate work_recovery. Reuse the original journal
    # and the exact generation. Never replace a live, waiting or unknown call.
    if row["turn_status"] not in ("failed", "completed", "needs_reconciliation"):
        return
    turn_id = row["turn_id"]
    checkpoint = recovery.runtime.journal.checkpoint(turn_id)
    if not checkpoint or not checkpoint.get("history"):
        return
    payload = json.loads(checkpoint["history"][0]["content"])
    action = recovery.prepare(delivery, payload, actor)
    if not action:
        return
    recovery.claim(action, turn_id, payload)
    recovery.resume(turn_id, checkpoint["generation"])
    if db.execute("SELECT 1 FROM execution_receipts WHERE turn_id=? AND state='started'", (turn_id,)).fetchone():
        recovery.finished(turn_id, "needs_reconciliation")
    else:
        recovery.finished(turn_id, row["turn_status"])


def _repair_assignments(recovery, teams):
    # Include pre-registration assignments and the first handoff after a queued
    # goal activates. Neither a chat message nor a closed goal is eligible.
    rows = recovery.db.execute("""
        SELECT m.team_id,m.id AS message_id,COALESCE(a.seq,m.seq) AS event_id,
               CASE WHEN a.seq IS NULL THEN 'message' ELSE 'goal.active' END AS purpose
        FROM team_messages m LEFT JOIN team_goals g ON g.source_message_id=m.id
        LEFT JOIN collaboration_events a ON a.object_id=g.id AND a.team_id=g.team_id AND a.type='goal.activated'
        WHERE m.kind='assignment' AND m.sender_id=?
        AND NOT EXISTS (SELECT 1 FROM goal_terminal_facts f WHERE f.source_message_id=m.id)
        AND (g.id IS NULL OR (g.status='active'
            AND NOT EXISTS (SELECT 1 FROM delegation_proposals p WHERE p.goal_id=g.id)
            AND NOT EXISTS (SELECT 1 FROM delegation_tasks t WHERE t.goal_id=g.id)))""", (OPERATOR_ID,)).fetchall()
    chat = recovery.collaboration
    for notice in rows:
        team_id = notice["team_id"]
        try:
            if team_id not in teams:
                teams[team_id] = chat.teams.get(team_id)
            actor = chat.goal_lifecycle._lead_principal(teams[team_id])
            _restore(recovery, actor, notice)
        except (TeamNotFound, CollaborationForbidden, CollaborationInvalid):
            continue


def _repair_activations(recovery, teams):
    # Normally the preceding terminal notice carries the activation. A missing
    # notice must not strand the queue. Reuse the queued goal's registration
    # event and authorized brief as the stable fallback, without creating chat.
    db, chat = recovery.db, recovery.collaboration
    for (team_id,) in db.execute("""SELECT DISTINCT team_id FROM team_goals q WHERE q.status='queued'
            AND NOT EXISTS (SELECT 1 FROM team_goals g WHERE g.team_id=q.team_id AND g.status='active')""").fetchall():
        try:
            activation = chat.goal_lifecycle.next_eligible_queued_goal(team_id)
            if not activation:
                continue
            if team_id not in teams:
                teams[team_id] = chat.teams.get(team_id)
            actor = chat.goal_lifecycle._lead_principal(teams[team_id])
            if db.execute("""SELECT 1 FROM message_deliveries
                    WHERE session_id=? AND purpose='goal.terminal' AND status IN ('pending','running')""",
                    (actor.session_id,)).fetchone():
                continue
            goal = db.execute("SELECT seq, source_message_id FROM team_goals WHERE id=?",
                              (activation["goal_id"],)).fetchone()
            delivery = dict(event_id=goal["seq"], session_id=actor.session_id, purpose="goal.terminal",
                            team_id=team_id, message_id=goal["source_message_id"])
            payload = chat.execution_input(delivery, actor)
            payload["next_goal_activation"] = activation
            if recovery.prepare(delivery, payload, actor):
                db.execute("""INSERT OR IGNORE INTO message_deliveries(event_id, session_id, purpose, message_id)
                              VALUES (:event_id,:session_id,:purpose,:message_id)""", delivery)
        except (TeamNotFound, CollaborationForbidden, CollaborationInvalid):
            continue


def _repair_closures(recovery, teams):
    """A final answer can make a goal closeable long after its last task notice."""
    db, chat = recovery.db, recovery.collaboration
    rows = db.execute("""SELECT g.id, g.team_id, g.source_message_id, MAX(c.seq) AS event_id
        FROM team_goals g JOIN collaboration_events c ON c.team_id=g.team_id AND c.object_id=g.id
        WHERE g.status='active' AND c.type='goal.acceptance_updated'
        GROUP BY g.id""").fetchall()
    for row in rows:
        team_id = row["team_id"]
        try:
            if team_id not in teams:
                teams[team_id] = chat.teams.get(team_id)
            actor = chat.goal_lifecycle._lead_principal(teams[team_id])
            if db.execute("""SELECT 1 FROM message_deliveries WHERE session_id=?
                    AND purpose IN ('task.approved','goal.close_ready')
                    AND status IN ('pending','running')""", (actor.session_id,)).fetchone():
                continue
            delivery = dict(team_id=team_id, event_id=row["event_id"], session_id=actor.session_id,
                            message_id=row["source_message_id"], purpose="goal.close_ready")
            payload = chat.execution_input(delivery, actor)
            if recovery.prepare(delivery, payload, actor):
                # Eligibility can disappear between the scan and the claim.
                # Redeliver under a fresh event ID. The confirmation digest in
                # the work key, never the transport ID, controls the budget.
                delivery["event_id"] = chat._event(team_id, "work.close_ready", row["id"])
                db.execute("""INSERT INTO message_deliveries(event_id,session_id,purpose,message_id)
                    VALUES (:event_id,:session_id,:purpose,:message_id)""", delivery)
        except (TeamNotFound, CollaborationForbidden, CollaborationInvalid):
            continue


def repair_task_deliveries(recovery):
    chat = recovery.collaboration
    teams = {}
    _repair_assignments(recovery, teams)
    _repair_activations(recovery, teams)
    for row in recovery.db.execute("""
            SELECT r.data FROM team_goals g JOIN delegation_tasks t ON t.goal_id=g.id
            JOIN delegation_revisions r ON r.task_id=t.id AND r.revision=t.revision
            WHERE g.status='active'""").fetchall():
        task = json.loads(row["data"])
        team_id = task["team_id"]
        try:
            if team_id not in teams:
                teams[team_id] = chat.teams.get(team_id)
            team = teams[team_id]
            member, purposes = _recipient(chat.delegation, task, team["lead_member_id"])
            if not member:
                continue
            notice = _notice(recovery.db, task, member, purposes)
            session = next((m["session_id"] for m in team["members"] if m["member_id"] == member), None)
            actor = chat.auth.member(session) if session else None
            if notice and actor and chat.delegation._can_read(team_id, actor, task):
                _restore(recovery, actor, notice)
        except (TeamNotFound, CollaborationForbidden, CollaborationInvalid):
            # A revoked input or inaccessible notification is not replay authority.
            continue

    _repair_closures(recovery, teams)
