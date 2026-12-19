"""Keep an interrupted obligation small until it earns fresh, checked progress."""
from datetime import datetime, timezone
import hashlib
import unicodedata

from .journal import WORK_TURNS


FIELDS = {
    "completed": "Verified work already available, or explicitly none. Do not include private data.",
    "next_step": "One smaller operation on a single file, test or acceptance criterion.",
    "expected_result": "The specific file, assertion or review result this one operation should produce.",
    "verification": "One check for that result.",
    "deferred": "Other work explicitly deferred. Existing acceptance criteria still apply.",
}


def parse_plan(args):
    if not isinstance(args, dict) or args.keys() not in ({"next_step"}, FIELDS.keys()):
        return None
    if not all(isinstance(v, str) and 1 <= len(v.strip()) <= 500 for v in args.values()):
        return None
    return {k: v.strip() for k, v in args.items()}


def fingerprint(text):
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return hashlib.sha256("".join(c for c in normalized if c.isalnum()).encode()).hexdigest()


def record_focus(runtime, turn_id, step, next_step=None):
    runtime._event(turn_id, "work.focused", step=step,
                   plan=fingerprint(next_step) if next_step else None,
                   occurred_at=datetime.now(timezone.utc).isoformat())


def focus_at(runtime, turn_id, *, lead_only=False):
    """An answer may move work into a new transport turn. Use the same evidence scope as recovery."""
    prior = runtime.db.execute(f"""
        SELECT json_extract(payload,'$.step'), json_extract(payload,'$.plan') FROM events
        WHERE turn_id IN ({WORK_TURNS}) AND type='work.focused'
          AND (:all_steps OR json_extract(payload,'$.plan') IS NOT NULL)
        ORDER BY seq DESC LIMIT 1
    """, {"turn": turn_id, "all_steps": not lead_only}).fetchone()
    if prior and runtime.progress.last(turn_id) <= prior[0]:
        return prior
    return None
