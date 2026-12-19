"""Checkpoint windows earned by new evidence, with bounded no-progress recovery."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re

from .journal import WORK_TURNS
from .recovery_budget import PROGRESS_EVIDENCE_KINDS

OWNER_DELIVERIES = ("task.assigned", "task.updated", "task.ready", "task.returned")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def stage(payload):
    delivery = payload.get("delivery", {})
    purpose = payload.get("work_purpose", delivery.get("purpose"))
    if recheck := payload.get("recheck"):
        return {"return_submission": "review", "replace_result": "owner", "revise_task": "coordination"}[recheck["action"]]
    if payload.get("review_request"):
        return "review"
    if purpose in OWNER_DELIVERIES:
        return "owner"
    if (purpose in ("delegation.proposal", "task.approved", "task.replan", "goal.close_ready",
                    "goal.terminal", "clarification.resume")
            or payload.get("message", {}).get("kind") == "assignment"):
        return "coordination"
    return None


def hard_limit(window, kind):
    # Smaller host windows scale down the work/review caps. A small coordination
    # window can still cross a checkpoint to finish a multi-step registration.
    if kind == "owner":
        return min(80, 4 * window)
    if kind == "review":
        return min(60, 3 * window)
    if kind == "coordination":
        return min(20, 4 * window)
    return window * 5


class Progress:
    def __init__(self, runtime):
        self.runtime = runtime
        self.db = runtime.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS work_evidence (
                turn_id TEXT NOT NULL REFERENCES turns(id),
                step INTEGER NOT NULL,
                kind TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                PRIMARY KEY (turn_id, kind, fingerprint)
            );
            CREATE INDEX IF NOT EXISTS work_evidence_steps ON work_evidence(turn_id, step);
        """)

    def record(self, turn_id, step, name, raw, envelope):
        if not envelope.get("ok") or not self.db.execute(
                "SELECT 1 FROM work_recovery WHERE turn_id=?", (turn_id,)).fetchone():
            return
        value = envelope.get("result")
        if not isinstance(value, dict):
            return
        if name in ("create_file", "update_file", "apply_patch"):
            if not value.get("changed", True):
                return
            args = json.loads(raw)
            digest = value.get("sha256") or hashlib.sha256(args["content"].encode()).hexdigest()
            # An edit is a candidate. Rewriting the same bytes cannot earn another window.
            self._remember(turn_id, step, "edit", [value["path"], digest])
        elif name == "publish_artifact" and value.get("sha256"):
            self._remember(turn_id, step, "publication", [value["source_path"], value["sha256"]])
        elif name in ("run_validation", "verify_package"):
            evidence = [value.get("command_sha256"), value.get("package", {}).get("sha256"),
                        [(i.get("path"), i.get("sha256")) for i in value.get("inputs", [])],
                        value.get("assertions", {}).get("assertions", [])]
            if value.get("passed") and value.get("mode") != "probe":
                self._remember(turn_id, step, "verified", evidence)
            elif value.get("assertions", {}).get("status") == "failed":
                self._remember(turn_id, step, "finding", evidence)
        elif name == "run_command" and not value.get("timed_out"):
            if value.get("exit_code") == 0:
                self._checked_change(turn_id, step, json.loads(raw)["command"].strip())
        elif name in {"register_goal", "update_goal_acceptance", "create_proposal", "confirm_proposal",
                      "counter_proposal", "assign_task", "update_task", "submit_with_evidence",
                      "submit_result", "review_result", "close_goal"}:
            self._remember(turn_id, step, "transition", [name, value.get("event_id"), value.get("submission_id")])

    def _checked_change(self, turn_id, step, command):
        # Shell success by itself says nothing about a change. Recognize only
        # a direct, single-file check immediately after the matching write.
        # Broader checks need the structured assertions of run_validation.
        match = re.fullmatch(r"(?:test -s|python3? -m (?:py_compile|json.tool)) ([\w./-]+)", command)
        if not match:
            return
        last = self.db.execute("""SELECT name, arguments, result FROM execution_receipts
            WHERE turn_id=? AND state='completed'
              AND name IN ('create_file','update_file','apply_patch','delete_file','run_command')
            ORDER BY step DESC, position DESC LIMIT 1 OFFSET 1""", (turn_id,)).fetchone()
        if not last or last["name"] not in ("create_file", "update_file", "apply_patch"):
            return
        result = json.loads(last["result"])
        edit = result.get("result", {})
        if not result.get("ok") or not edit.get("changed", True) or edit.get("path") != match[1]:
            return
        digest = edit.get("sha256")
        if not digest:
            args = json.loads(json.loads(last["arguments"]))
            digest = hashlib.sha256(args["content"].encode()).hexdigest()
        self._remember(turn_id, step, "checked_change", [edit["path"], digest])

    def _remember(self, turn_id, step, kind, value):
        now = datetime.now(timezone.utc).isoformat()
        row = self.db.execute(f"""INSERT OR IGNORE INTO work_evidence
            SELECT :turn, :step, :kind, :fingerprint, :now WHERE NOT EXISTS (
                SELECT 1 FROM work_evidence WHERE turn_id IN ({WORK_TURNS})
                    AND kind=:kind AND fingerprint=:fingerprint)""",
            {"turn": turn_id, "step": step, "kind": kind, "fingerprint": _digest(value), "now": now})
        if row.rowcount and kind != "edit":
            if kind in PROGRESS_EVIDENCE_KINDS:
                self.runtime.recovery.budgets.note_evidence(turn_id, kind)
            self.runtime._event(turn_id, "work.progress", step=step, kind=kind, occurred_at=now)

    def last(self, turn_id):
        return self.db.execute(f"""SELECT COALESCE(MAX(step),0) FROM work_evidence
            WHERE turn_id IN ({WORK_TURNS}) AND kind!='edit'""", {"turn": turn_id}).fetchone()[0]

    def guidance(self, turn_id, step, budget, kind):
        """Persist hints once per boundary, never as fabricated user messages."""
        if not kind:
            return ""
        since = step - self.last(turn_id)
        hints = []
        if budget - step <= 4:
            if budget - step == 4:
                self._mark(turn_id, "work.budget_warning", step)
            hints.append(f"{budget-step} decisions left until the checkpoint. Save concrete work and verification now.")
        if since >= 6:
            if since == 6:
                self._mark(turn_id, "work.narrowed", step)
            hints.append("No new verified progress. Stop repeating listings, reads and failed checks. "
                         "Pick the smallest unfinished criterion. Change one file or run a decisive test.")
        plan = self.db.execute("SELECT attempts FROM work_recovery WHERE turn_id=?", (turn_id,)).fetchone()
        if plan and plan[0]:
            hints.append(f"Automatic recovery {plan[0]}. Keep prior tool receipts. Avoid repeating effects. "
                         "Use one small tool call at a time. Split large edits with apply_patch.")
        if not hints:
            return ""
        hints.append({
            "owner": "Use prepare_delivery then submit_with_evidence for the current versions. Text alone does not deliver.",
            "review": "Check remaining criteria and record an evidence-based decision via review_result.",
            "coordination": "Complete the required coordination action and yield. Never request an operator retry.",
        }[kind])
        return "\n\n" + " ".join(hints)

    def _mark(self, turn_id, event, step):
        if not self.db.execute("""SELECT 1 FROM events WHERE turn_id=? AND type=?
                                  AND json_extract(payload, '$.step')=?""", (turn_id, event, step)).fetchone():
            self.runtime._event(turn_id, event, step=step)
