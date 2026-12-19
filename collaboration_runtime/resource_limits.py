"""Optional resource limits for formal work on a single operator assignment."""
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class GoalModelLimits:
    decisions: int | None = None
    reported_tokens: int | None = None

    def __post_init__(self):
        for name, value in (("model_decisions", self.decisions), ("reported_tokens", self.reported_tokens)):
            if value is not None and (type(value) is not int or not 0 < value < 2**63):
                raise ValueError(f"runtime.max_goal_{name} must be a positive integer")

    def _limit(self, db, source):
        # Use the same committed, sanitized usage as the report, even for incomplete streams.
        # Missing provider counters are unknown, so this is a stop-before-next-decision policy.
        decisions, tokens = db.execute("""
            SELECT COUNT(*) FILTER (WHERE type='model.admitted'),
                   TOTAL(CASE WHEN type='model.attempt' THEN json_extract(payload, '$.usage.total_tokens') END)
            FROM work_recovery JOIN events USING(turn_id)
            WHERE source_id=? AND type IN ('model.admitted', 'model.attempt')
        """, (source,)).fetchone()
        if self.decisions and decisions >= self.decisions:
            return f"模型决策次数已达到上限（{self.decisions} 次）"
        if self.reported_tokens and tokens >= self.reported_tokens:
            return f"服务商已报告的模型用量达到上限（{self.reported_tokens} token）"
        return None

    def admit(self, runtime, turn_id, task):
        if not self.decisions and not self.reported_tokens:
            return True
        db = runtime.db
        # Reserve before awaiting the provider. A crash, retry or role change cannot refund a decision.
        with db:
            db.execute("BEGIN IMMEDIATE")
            scope = db.execute("""
                SELECT r.source_id, m.team_id, g.id AS goal_id, g.revision
                FROM work_recovery r JOIN members m USING(session_id)
                LEFT JOIN team_goals g ON g.team_id=m.team_id AND g.source_message_id=r.source_id
                LEFT JOIN goal_terminal_facts f ON f.source_message_id=r.source_id
                WHERE r.turn_id=? AND f.source_message_id IS NULL AND (g.id IS NULL OR g.status IN ('queued','active'))
            """, (turn_id,)).fetchone()
            if not scope:
                return True  # ordinary chat, standalone sessions and post-close confirmations
            source = scope["source_id"]
            reason = self._limit(db, source)
            if not reason:
                runtime._event(turn_id, "model.admitted", occurred_at=datetime.now(timezone.utc).isoformat())
                return True

        runtime.collaboration.goal_lifecycle._host_terminal(
            scope["team_id"], scope["goal_id"], scope["revision"], "failed", f"model-limit:{source}",
            reason + "。已停止本目标的后续工作，已完成的记录仍可查看。", [reason],
            guard=lambda: bool(self._limit(db, source)), originating_task=task,
            unregistered_source=source if not scope["goal_id"] else None,
        )
        return False
