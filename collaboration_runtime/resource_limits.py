"""Optional resource limits for formal work on a single operator assignment."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math

from . import goal_budget


@dataclass(frozen=True)
class GoalModelLimits:
    decisions: int | None = None
    reported_tokens: int | None = None
    seconds: int | float | None = None

    def __post_init__(self):
        for name, value in (("model_decisions", self.decisions), ("reported_tokens", self.reported_tokens)):
            if value is not None and (type(value) is not int or not 0 < value < 2**63):
                raise ValueError(f"runtime.max_goal_{name} must be a positive integer")
        if self.seconds is not None and (
            isinstance(self.seconds, bool)
            or not isinstance(self.seconds, (int, float))
            or not math.isfinite(self.seconds)
            or self.seconds <= 0
        ):
            raise ValueError("runtime.max_goal_model_seconds must be a positive finite number")

    def initialize(self, db):
        goal_budget.ensure_tables(db)

    @staticmethod
    def paused(db, source_id) -> bool:
        return goal_budget.paused(db, source_id)

    @staticmethod
    def _usage(db, source):
        return db.execute("""
            SELECT
                COUNT(*) FILTER (WHERE type = 'model.admitted') AS decisions,
                TOTAL(CASE
                    WHEN type = 'model.attempt'
                     AND json_type(payload, '$.usage.total_tokens') IN ('integer', 'real')
                     AND json_extract(payload, '$.usage.total_tokens') >= 0
                    THEN json_extract(payload, '$.usage.total_tokens') ELSE 0
                END) AS tokens,
                TOTAL(CASE
                    WHEN type = 'model.timing'
                     AND json_type(payload, '$.duration_ms') IN ('integer', 'real')
                     AND json_extract(payload, '$.duration_ms') >= 0
                    THEN json_extract(payload, '$.duration_ms') ELSE 0
                END) AS duration_ms
            FROM work_recovery JOIN events USING(turn_id)
            WHERE source_id = ? AND type IN ('model.admitted', 'model.attempt', 'model.timing')
        """, (source,)).fetchone()

    def _ceilings(self, db, source):
        prior = db.execute("""
            SELECT base_usage FROM goal_budget_pauses WHERE source_id=? AND decision='continue'
            ORDER BY rowid DESC LIMIT 1
        """, (source,)).fetchone()
        base = json.loads(prior[0]) if prior else (0, 0, 0)
        return (base[0] + (self.decisions or 0), base[1] + (self.reported_tokens or 0),
                base[2] + (self.seconds or 0) * 1000)

    def refill_base(self, db, source):
        # Preserve unused allowance. A single large response may have crossed
        # several rounds, so start the next grant above all accounted usage.
        used = self._usage(db, source)
        return json.dumps([max(cap, count) for cap, count in zip(self._ceilings(db, source), used)])

    def _limit(self, db, source):
        decisions, tokens, elapsed_ms = self._usage(db, source)
        calls, token_cap, duration = self._ceilings(db, source)
        if self.decisions and decisions >= calls:
            return f"模型决策额度已用尽（累计上限 {calls} 次）"
        if self.reported_tokens and tokens >= token_cap:
            return f"服务商报告的模型用量额度已用尽（累计上限 {int(token_cap)} token）"
        if self.seconds and elapsed_ms >= duration:
            return f"模型累计运行时间额度已用尽（累计上限 {duration / 1000:g} 秒）"
        return None

    def admit(self, runtime, turn_id, task):
        if not self.decisions and not self.reported_tokens and not self.seconds:
            row = runtime.db.execute(
                "SELECT source_id FROM work_recovery WHERE turn_id = ?", (turn_id,),
            ).fetchone()
            return row is None or not goal_budget.paused(runtime.db, row["source_id"])
        db = runtime.db
        # Reserve before awaiting the provider. A crash, retry or role change cannot refund a decision.
        with db:
            db.execute("BEGIN IMMEDIATE")
            scope = db.execute("""
                SELECT r.source_id, m.team_id
                FROM work_recovery r
                JOIN members m USING(session_id)
                JOIN team_messages source
                  ON source.id = r.source_id AND source.team_id = m.team_id
                 AND source.kind = 'assignment'
                LEFT JOIN team_goals g
                  ON g.team_id = m.team_id AND g.source_message_id = r.source_id
                LEFT JOIN goal_terminal_facts f ON f.source_message_id = r.source_id
                WHERE r.turn_id = ?
                  AND f.source_message_id IS NULL
                  AND (g.id IS NULL OR g.status IN ('queued', 'active'))
            """, (turn_id,)).fetchone()
            if not scope:
                return True  # ordinary chat, standalone sessions and post-close confirmations
            source = scope["source_id"]
            if goal_budget.paused(db, source):
                return False
            reason = self._limit(db, source)
            if reason:
                goal_budget.record_pause(db, scope["team_id"], source, reason)
                return False
            runtime._event(turn_id, "model.admitted", occurred_at=datetime.now(timezone.utc).isoformat())
            return True
