"""Durable execution checkpoints and tool receipts.

All operations use the supplied SQLite connection. The caller owns transaction
boundaries and must serialize writes to a connection; no method commits.
"""
from __future__ import annotations

import json
import sqlite3


GOAL_CONFIRMATION_PHASE = "goal_confirmation"

# A human answer or approval has a new transport turn but the same action key.
# Always include the current turn, including unscheduled work without a key.
WORK_TURNS = """
    SELECT :turn UNION ALL
    SELECT prior.turn_id FROM work_recovery cur
    JOIN work_recovery prior ON cur.action_key=prior.action_key
    WHERE cur.turn_id=:turn AND prior.turn_id!=cur.turn_id
"""


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _effect_arguments(name, arguments, readers):
    """Validate and compare the same effective fields used by the business tools."""
    from pydantic import ValidationError
    from .collaboration import MemberMessageInput
    from .workspace import PublishArgs, WorkspaceNotFound

    try:
        if name == "send_message":
            values = dict(arguments)
            values.setdefault("request_id", "recovery-comparison")
            values = MemberMessageInput.model_validate(values).model_dump(exclude={"request_id"})
            values["mentions"] = sorted(set(values["mentions"]))
        else:
            values = PublishArgs.model_validate(arguments).model_dump()
            values["reader_session_ids"] = sorted(readers(values["reader_session_ids"]))
        return values
    except (ValidationError, TypeError, ValueError, WorkspaceNotFound):
        return None


class ExecutionJournal:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self.db.execute('''CREATE TABLE IF NOT EXISTS execution_checkpoints (
            turn_id TEXT PRIMARY KEY, generation INTEGER NOT NULL,
            step INTEGER NOT NULL, phase TEXT NOT NULL,
            history TEXT NOT NULL, pending TEXT NOT NULL
        )''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS execution_receipts (
            turn_id TEXT NOT NULL, step INTEGER NOT NULL, position INTEGER NOT NULL,
            state TEXT NOT NULL, generation INTEGER NOT NULL,
            call_id TEXT NOT NULL, name TEXT NOT NULL, arguments TEXT NOT NULL,
            result TEXT,
            PRIMARY KEY (turn_id, step, position),
            FOREIGN KEY (turn_id) REFERENCES execution_checkpoints(turn_id)
        )''')

    def checkpoint(self, turn_id: str) -> dict | None:
        row = self.db.execute(
            'SELECT generation, step, phase, history, pending FROM execution_checkpoints WHERE turn_id = ?',
            (turn_id,),
        ).fetchone()
        if row is None:
            return None
        return {'generation': row[0], 'step': row[1], 'phase': row[2],
                'history': json.loads(row[3]), 'pending': json.loads(row[4])}

    def create(self, turn_id: str, history: list) -> None:
        self.db.execute(
            'INSERT INTO execution_checkpoints VALUES (?, 1, 0, ?, ?, ?)',
            (turn_id, 'model', _encode(history), _encode([])),
        )

    def current(self, turn_id: str, generation: int) -> bool:
        return self.db.execute(
            'SELECT 1 FROM execution_checkpoints WHERE turn_id = ? AND generation = ?',
            (turn_id, generation),
        ).fetchone() is not None

    def advance(self, turn_id: str, generation: int, step: int, phase: str, history: list) -> bool:
        if phase not in ('model', 'tools'):
            raise ValueError('invalid checkpoint phase')
        cursor = self.db.execute('''UPDATE execution_checkpoints SET step = ?, phase = ?, history = ?
                                    WHERE turn_id = ? AND generation = ?''',
                                 (step, phase, _encode(history), turn_id, generation))
        return cursor.rowcount == 1

    def begin_goal_confirmation(self, turn_id: str, generation: int, step: int) -> bool:
        cursor = self.db.execute("""
            UPDATE execution_checkpoints SET phase = ?
            WHERE turn_id = ? AND generation = ? AND step = ? AND phase = 'tools'
        """, (GOAL_CONFIRMATION_PHASE, turn_id, generation, step))
        return cursor.rowcount == 1

    def confirming_goal(self, turn_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM execution_checkpoints WHERE turn_id = ? AND phase = ?",
                               (turn_id, GOAL_CONFIRMATION_PHASE)).fetchone() is not None

    def next_generation(self, turn_id: str) -> int:
        cursor = self.db.execute(
            'UPDATE execution_checkpoints SET generation = generation + 1 WHERE turn_id = ?', (turn_id,),
        )
        if cursor.rowcount != 1:
            raise KeyError(turn_id)
        return self.db.execute('SELECT generation FROM execution_checkpoints WHERE turn_id = ?',
                               (turn_id,)).fetchone()[0]

    def queue_input(self, turn_id: str, text: str) -> None:
        row = self.db.execute('SELECT pending FROM execution_checkpoints WHERE turn_id = ?', (turn_id,)).fetchone()
        if row is None:
            raise KeyError(turn_id)
        pending = json.loads(row[0])
        pending.append(text)
        self.db.execute('UPDATE execution_checkpoints SET pending = ? WHERE turn_id = ?',
                        (_encode(pending), turn_id))

    def drain_inputs(self, turn_id: str, generation: int) -> list:
        row = self.db.execute('SELECT pending FROM execution_checkpoints WHERE turn_id = ? AND generation = ?',
                              (turn_id, generation)).fetchone()
        if row is None:
            return []
        cursor = self.db.execute('UPDATE execution_checkpoints SET pending = ? WHERE turn_id = ? AND generation = ?',
                                 (_encode([]), turn_id, generation))
        return json.loads(row[0]) if cursor.rowcount == 1 else []

    def earlier_effect(self, turn_id, generation, name, raw_arguments, *, readers):
        """Find an acknowledged effect from an earlier attempt of this exact action."""
        if name not in ("send_message", "publish_artifact"):
            return None
        try:
            arguments = json.loads(raw_arguments)
        except (TypeError, ValueError):
            return None
        if not isinstance(arguments, dict):
            return None
        arguments = _effect_arguments(name, arguments, readers)
        if arguments is None:
            return None
        rows = self.db.execute(f"""
            SELECT arguments, result FROM execution_receipts
            WHERE turn_id IN ({WORK_TURNS}) AND (turn_id != :turn OR generation < :generation)
              AND name=:name AND state='completed' AND json_extract(result,'$.ok')=1
            ORDER BY step DESC,position DESC
        """, {"turn": turn_id, "generation": generation, "name": name})
        for encoded, result in rows:
            prior = json.loads(json.loads(encoded))
            request_id = prior.get("request_id") if name == "send_message" else None
            normalized = _effect_arguments(name, prior, readers)
            if normalized != arguments:
                continue
            if name == "send_message":
                if request_id:
                    return request_id
            elif not normalized["force_new_version"]:
                return json.loads(result)["result"]["version_id"]
        return None

    def granted_steps(self, turn_id):
        return self.db.execute(f"""
            SELECT COALESCE(SUM(json_extract(payload,'$.extra_steps')),0)
            FROM events WHERE turn_id IN ({WORK_TURNS}) AND type='model.retry_requested'
        """, {"turn": turn_id}).fetchone()[0]

    def receipt(self, turn_id: str, step: int, position: int) -> dict | None:
        row = self.db.execute('''SELECT state, generation, call_id, name, arguments, result
                                 FROM execution_receipts WHERE turn_id = ? AND step = ? AND position = ?''',
                              (turn_id, step, position)).fetchone()
        if row is None:
            return None
        return {'state': row[0], 'generation': row[1], 'call_id': row[2], 'name': row[3],
                'arguments': json.loads(row[4]), 'result': json.loads(row[5]) if row[5] is not None else None}

    def start_tool(self, turn_id: str, generation: int, step: int, position: int,
                   call_id: str, name: str, arguments) -> bool:
        encoded = _encode(arguments)
        cursor = self.db.execute('''INSERT INTO execution_receipts
            (turn_id, step, position, state, generation, call_id, name, arguments, result)
            SELECT ?, ?, ?, 'started', ?, ?, ?, ?, NULL
            WHERE EXISTS (SELECT 1 FROM execution_checkpoints WHERE turn_id = ? AND generation = ?)
            ON CONFLICT(turn_id, step, position) DO UPDATE SET generation = excluded.generation
            WHERE execution_receipts.state = 'started'
              AND execution_receipts.call_id = excluded.call_id
              AND execution_receipts.name = excluded.name
              AND execution_receipts.arguments = excluded.arguments
              AND EXISTS (SELECT 1 FROM execution_checkpoints WHERE turn_id = excluded.turn_id
                          AND generation = excluded.generation)''',
            (turn_id, step, position, generation, call_id, name, encoded, turn_id, generation))
        return cursor.rowcount == 1

    def complete_tool(self, turn_id: str, generation: int, step: int, position: int, result) -> bool:
        cursor = self.db.execute('''UPDATE execution_receipts SET state = 'completed', result = ?
            WHERE turn_id = ? AND step = ? AND position = ? AND state = 'started' AND generation = ?
              AND EXISTS (SELECT 1 FROM execution_checkpoints WHERE turn_id = ? AND generation = ?)''',
            (_encode(result), turn_id, step, position, generation, turn_id, generation))
        return cursor.rowcount == 1
