"""Durable recovery credits for long-running work actions.

``work_recovery.attempts`` remains the cumulative audit count. Long-running
work also has two independent limits:

* three consecutive transient request failures, reset by a completed model
  decision;
* four recovery requests without new deduplicated work evidence.

State is keyed by action. Runtime polling observes only new terminal model
events for the current turn after its stored cursor. Only startup migration
scans existing work_recovery rows, never events or work_evidence.
"""
from __future__ import annotations

import json
import time


MAX_CONSECUTIVE_FAILURES = 3
MAX_AUTOMATIC_RETRIES = 2
MAX_NO_PROGRESS_RECOVERIES = 4
PROGRESS_EVIDENCE_KINDS = frozenset({
    "verified", "finding", "publication", "checked_change", "transition",
})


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
        # Old rows had at most two automatic retries in total. Give historical
        # rows only the remaining retries instead of four fresh credits.
        remaining = max(0, MAX_AUTOMATIC_RETRIES - attempts)
        recovery_count = MAX_NO_PROGRESS_RECOVERIES - remaining
        failure_count = min(MAX_CONSECUTIVE_FAILURES - 1, attempts + int(retrying))
        return failure_count, recovery_count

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
                failure_count, recovery_count = self._legacy_counts(
                    row["attempts"], retrying=bool(row["retrying"]),
                )
                self.db.execute("""
                    INSERT OR IGNORE INTO work_recovery_budget
                    (action_key, failure_count, recovery_count, event_seq, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                """, (row["action_key"], failure_count, recovery_count, cursor, now))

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

    def can_schedule(self, action_key):
        row = self._get(action_key)
        return bool(
            row
            and row["failure_count"] < MAX_CONSECUTIVE_FAILURES
            and row["recovery_count"] < MAX_NO_PROGRESS_RECOVERIES
        )

    def reserve_recovery(self, action_key, turn_id):
        """Spend one shared no-progress credit for an actual recovery request."""
        row = self.observe(turn_id, action_key)
        if (not row
                or row["failure_count"] >= MAX_CONSECUTIVE_FAILURES
                or row["recovery_count"] >= MAX_NO_PROGRESS_RECOVERIES):
            return False
        cursor = self.db.execute("""
            UPDATE work_recovery_budget
            SET recovery_count=recovery_count+1, updated_at=?
            WHERE action_key=? AND recovery_count<?
              AND failure_count<?
        """, (
            time.time(), action_key, MAX_NO_PROGRESS_RECOVERIES,
            MAX_CONSECUTIVE_FAILURES,
        ))
        return cursor.rowcount == 1

    def note_evidence(self, turn_id, kind):
        """New deduplicated evidence refreshes only the no-progress allowance."""
        if kind not in PROGRESS_EVIDENCE_KINDS:
            return
        work = self.db.execute(
            "SELECT action_key FROM work_recovery WHERE turn_id=?", (turn_id,),
        ).fetchone()
        if work is None or not work["action_key"]:
            return
        self.db.execute("""
            UPDATE work_recovery_budget
            SET recovery_count=0, updated_at=?
            WHERE action_key=?
        """, (time.time(), work["action_key"]))
