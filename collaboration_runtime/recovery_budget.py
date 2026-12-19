"""Consecutive request failures are scoped to a durable action.

Attempts and the legacy recovery_count are audit counters only. A completed
model decision breaks the failure streak regardless of the tools it chose.
"""
from __future__ import annotations

import json
import time


MAX_CONSECUTIVE_FAILURES = 3
MAX_UNFINISHED_STOPS = 3


class RecoveryBudgets:
    def __init__(self, recovery):
        self.db = recovery.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS work_recovery_budget (
                action_key TEXT PRIMARY KEY,
                failure_count INTEGER NOT NULL,
                recovery_count INTEGER NOT NULL,
                event_seq INTEGER NOT NULL,
                updated_at REAL NOT NULL
            );
        """)
        self._backfill_legacy()

    def _max_event_seq(self):
        return self.db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]

    @staticmethod
    def _legacy_counts(attempts, *, retrying=False):
        attempts = max(0, int(attempts or 0))
        # Without a cursor, count a pending failure and the retries already attempted.
        return min(MAX_CONSECUTIVE_FAILURES, attempts + int(retrying))

    def _backfill_legacy(self):
        """One-time conservative migration; later polling uses primary keys."""
        rows = self.db.execute("""
            SELECT action_key, MAX(attempts) AS attempts,
                   MAX(CASE WHEN state='retrying' THEN 1 ELSE 0 END) AS retrying
            FROM work_recovery WHERE action_key IS NOT NULL
            GROUP BY action_key
        """).fetchall()
        if not rows:
            return
        cursor = self._max_event_seq()
        now = time.time()
        with self.db:
            for row in rows:
                failure_count = self._legacy_counts(
                    row["attempts"], retrying=bool(row["retrying"]),
                )
                self.db.execute("""
                    INSERT OR IGNORE INTO work_recovery_budget
                    (action_key, failure_count, recovery_count, event_seq, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                """, (row["action_key"], failure_count, row["attempts"], cursor, now))

    def _get(self, action_key):
        if not action_key:
            return None
        return self.db.execute(
            "SELECT * FROM work_recovery_budget WHERE action_key=?", (action_key,),
        ).fetchone()

    def on_claim(self, action_key):
        """Initialize a genuinely new action while preserving existing state."""
        if not action_key:
            return
        self.db.execute("""
            INSERT OR IGNORE INTO work_recovery_budget
            (action_key, failure_count, recovery_count, event_seq, updated_at)
            VALUES (?, 0, 0, ?, ?)
        """, (action_key, self._max_event_seq(), time.time()))

    def observe(self, turn_id, action_key):
        """Apply only model outcomes newer than this action's stored cursor."""
        row = self._get(action_key)
        if row is None:
            return None
        events = self.db.execute("""
            SELECT seq, type, payload FROM events
            WHERE turn_id=? AND seq>? AND type IN ('model.completed','model.failed')
            ORDER BY seq
        """, (turn_id, row["event_seq"])).fetchall()
        if not events:
            return row
        failure_count = row["failure_count"]
        for event in events:
            if event["type"] == "model.completed":
                failure_count = 0
                continue
            try:
                transient = bool(json.loads(event["payload"]).get("transient"))
            except (TypeError, ValueError, AttributeError):
                transient = False
            if transient:
                failure_count = min(MAX_CONSECUTIVE_FAILURES, failure_count + 1)
        self.db.execute("""
            UPDATE work_recovery_budget
            SET failure_count=?, event_seq=?, updated_at=?
            WHERE action_key=?
        """, (failure_count, events[-1]["seq"], time.time(), action_key))
        return self._get(action_key)

    def reserve_recovery(self, action_key, turn_id):
        """The caller serializes the decision with the turn's state transition."""
        row = self.observe(turn_id, action_key)
        if not row or row["failure_count"] >= MAX_CONSECUTIVE_FAILURES:
            return False
        self.db.execute("""
            UPDATE work_recovery_budget SET recovery_count=recovery_count+1, updated_at=?
            WHERE action_key=?
        """, (time.time(), action_key))
        return True

    def unfinished_streak(self, turn_id):
        """Count successive stops, never judge tool choice, output or evidence.

        A tool batch, new input or Lead instruction ends a run of text-only
        stops. A new answer delivery naturally starts a new conversation turn.
        """
        recent = self.db.execute("""
            SELECT type FROM events WHERE turn_id=? AND (
                type IN ('work.unfinished','review.incomplete','turn.input_applied','work.directed')
                OR (type='model.completed' AND json_extract(payload,'$.tool_count')>0
                    AND NOT COALESCE(json_extract(payload,'$.discarded'),0)))
            ORDER BY seq DESC LIMIT ?
        """, (turn_id, MAX_UNFINISHED_STOPS))
        count = 0
        for event in recent:
            if event["type"] not in ("work.unfinished", "review.incomplete"):
                break
            count += 1
        return count
