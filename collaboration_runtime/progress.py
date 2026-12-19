"""Record deduplicated facts for the activity view and reports only."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re

from .journal import WORK_TURNS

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
            self.runtime._event(turn_id, "work.progress", step=step, kind=kind, occurred_at=now)
