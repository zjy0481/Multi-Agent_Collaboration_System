"""Persistent operator decisions for exhausted goal model budgets."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from .teams import TeamConflict, TeamNotFound


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def ensure_tables(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS goal_budget_pauses (
            pause_id TEXT PRIMARY KEY,
            team_id TEXT NOT NULL REFERENCES teams(team_id),
            source_id TEXT NOT NULL REFERENCES team_messages(id),
            reason TEXT NOT NULL,
            decision TEXT CHECK (
                decision IS NULL OR decision IN
                ('continue', 'stop', 'completed', 'cancelled', 'failed', 'expired')
            ),
            created_at TEXT NOT NULL,
            decided_at TEXT,
            base_usage TEXT
        )
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS goal_budget_one_pending
        ON goal_budget_pauses(source_id) WHERE decision IS NULL
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS goal_budget_team_pending
        ON goal_budget_pauses(team_id, created_at) WHERE decision IS NULL
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS goal_budget_source_decision
        ON goal_budget_pauses(source_id, decision)
    """)


def paused(db, source_id):
    return db.execute("""
        SELECT 1 FROM goal_budget_pauses WHERE source_id=? AND decision IS NULL
    """, (source_id,)).fetchone() is not None


def record_pause(db, team_id, source_id, reason):
    # Same immediate transaction as the final admission check.
    db.execute("""
        INSERT INTO goal_budget_pauses (pause_id, team_id, source_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?)
    """, (uuid4().hex, team_id, source_id, reason, now_iso()))


def _open(db, team_id, pause_id=None):
    # Team and source are checked together for both projection and execution.
    deadline = ""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='goal_deadlines'").fetchone():
        deadline = """AND NOT EXISTS (SELECT 1 FROM goal_deadlines d WHERE d.goal_id=g.id
                                      AND julianday(d.deadline_at)<=julianday('now'))"""
    return db.execute(f"""
        SELECT p.*, g.id AS goal_id, g.revision
        FROM goal_budget_pauses p JOIN team_messages m ON m.id=p.source_id AND m.team_id=p.team_id
        LEFT JOIN team_goals g ON g.team_id=p.team_id AND g.source_message_id=p.source_id
        WHERE p.team_id=:team AND (:pause IS NULL OR p.pause_id=:pause)
          AND p.decision IS NULL AND m.kind='assignment' AND (g.id IS NULL OR g.status IN ('active','queued'))
          AND NOT EXISTS (SELECT 1 FROM goal_terminal_facts f WHERE f.source_message_id=p.source_id)
          {deadline}
        ORDER BY p.created_at, p.pause_id
    """, {"team": team_id, "pause": pause_id})


def pending_requests(db, team_id):
    if not db.execute("""SELECT 1 FROM goal_budget_pauses WHERE team_id=? AND decision IS NULL""",
                      (team_id,)).fetchone():
        return []
    return [{"pause_id": row["pause_id"], "source_message_id": row["source_id"], "reason": row["reason"]}
            for row in _open(db, team_id)]


def finish(db, team_id, source_id, outcome, when, pause_id=None):
    """Called inside the terminal transaction. A stale stop rolls back the cancellation."""
    if pause_id:
        if outcome != "cancelled" or not _open(db, team_id, pause_id).fetchone():
            raise TeamConflict("The budget decision is no longer pending")
        decision = "stop"
    else:
        decision = "expired" if outcome == "timed_out" else outcome
    updated = db.execute("""
        UPDATE goal_budget_pauses SET decision=?, decided_at=?
        WHERE team_id=? AND source_id=? AND decision IS NULL AND (? IS NULL OR pause_id=?)
    """, (decision, when, team_id, source_id, pause_id, pause_id))
    if pause_id and updated.rowcount != 1:
        raise TeamConflict("The budget decision belongs to another assignment")


def decide(chat, team_id, actor, pause_id, decision):
    from .collaboration import CollaborationForbidden, CollaborationInvalid
    from .goal_lifecycle import PreRegistrationTerminationInput, TerminalInput

    if not actor.is_operator:
        raise CollaborationForbidden("Only the local operator can decide budget requests")
    if decision not in ("continue", "stop"):
        raise CollaborationInvalid("Unknown budget decision")
    db = chat.db
    with db:
        db.execute("BEGIN IMMEDIATE")
        chat.team(team_id, actor)
        prior = db.execute("""SELECT p.source_id, p.decision, f.goal_id, f.terminal_id
            FROM goal_budget_pauses p LEFT JOIN goal_terminal_facts f ON f.source_message_id=p.source_id
            WHERE p.team_id=? AND p.pause_id=?""", (team_id, pause_id)).fetchone()
        if not prior:
            raise TeamNotFound("Budget request not found")
        source = prior["source_id"]
        receipt = {"pause_id": pause_id, "source_message_id": source, "decision": decision,
                   "status": "continued" if decision == "continue" else "cancelled"}
        if prior["decision"]:
            if decision != prior["decision"]:
                raise TeamConflict("Budget request was already decided")
            if decision == "stop":
                receipt.update(goal_id=prior["goal_id"], terminal_id=prior["terminal_id"])
            return receipt
        pending = _open(db, team_id, pause_id).fetchone()
        if not pending:
            raise TeamConflict("Budget request expired")
        if decision == "continue":
            base = chat.runtime.model_limits.refill_base(db, source)
            db.execute("""
                UPDATE goal_budget_pauses SET decision='continue', decided_at=?, base_usage=?
                WHERE pause_id=? AND decision IS NULL
            """, (now_iso(), base, pause_id))
            chat.runtime.recovery.handoffs.restart_pickup(source)
            return receipt

    # The normal cancellation path owns the write lock and rechecks the pause.
    # No stop is recorded if freezing or cancelling the goal fails.
    fields = {"request_id": f"budget-stop:{pause_id}", "reason": "用户在模型额度用尽时停止目标"}
    goal_id = pending["goal_id"]
    if goal_id:
        result = chat.goal_lifecycle.terminate_goal(
            team_id, actor, goal_id,
            TerminalInput(**fields, expected_revision=pending["revision"], outcome="cancelled"),
            budget_pause_id=pause_id)
    else:
        result = chat.goal_lifecycle.terminate_before_registration(
            team_id, actor, source, PreRegistrationTerminationInput(**fields), budget_pause_id=pause_id)
    return {**receipt, "goal_id": goal_id, "terminal_id": result["terminal_id"]}
