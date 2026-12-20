"""Private, action-scoped working notes derived from completed tool receipts."""
import json
import re
from typing import Annotated

from pydantic import Field, StringConstraints, ValidationError

from .artifacts import ArtifactError
from .collaboration import Command
from .compaction import FILE_CHANGES, file_changed
from .journal import WORK_TURNS
from .observation import message_filter
from .validation_feedback import validation_feedback


NOTE = "record_work_note"
NoteText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class WorkNote(Command):
    topic: NoteText = Field(max_length=64, description="Reuse this key to replace an earlier finding.")
    finding: NoteText = Field(max_length=360, description="What the evidence showed and its scope. No raw logs.")
    source_step: int | None = Field(default=None, strict=True, ge=1,
                                    description="Earlier inspection step. Omit to cite the previous decision.")
    next_check: NoteText | None = Field(default=None, max_length=180)


NOTE_TOOL = {"type": "function", "function": {
    "name": NOTE,
    "description": (
        "Save a private conclusion for this task revision, e.g. a verified API, UI locator or diagnosis. "
        "Omit source_step to cite the preceding inspection. Can batch with the next action. "
        "Update the same topic when facts change. Never include credentials. Not submission evidence."
    ),
    "parameters": WorkNote.model_json_schema(),
}}


def _observation(name, result):
    """Keep counts, never command bodies or arbitrary stdout. No authority to certify tests."""
    if name in ("run_validation", "verify_package"):
        checks = result.get("assertions") or {}
        item = {"tool": name, "mode": result.get("mode", "test"), "exit_code": result.get("exit_code"),
                "browser": bool(result.get("browser")), "receipt_id": result.get("verification_receipt_id")}
        if item["mode"] != "probe":
            item["passed"] = result.get("passed")
            item["assertions"] = {k: checks[k] for k in ("total", "passed", "failed", "status") if k in checks}
            item["failed_ids"] = [a["id"][:64] for a in checks.get("assertions", [])
                                  if isinstance(a, dict) and a.get("passed") is False
                                  and isinstance(a.get("id"), str)][:4]
        return item
    if name == "run_command":
        for stream in ("stdout", "stderr"):
            text = (result.get(stream) or "")[-4096:]
            match = re.search(r"(?m)^Ran (\d{1,7}) tests? in [^\n]{1,50}\s+(OK|FAILED)\b", text)
            if match:
                return {"tool": name, "framework": "unittest", "reported_tests": int(match[1]),
                        "reported_status": match[2], "exit_code": result.get("exit_code")}
            match = re.search(r"(?m)^[= ]*((?:\d{1,7} (?:passed|failed|skipped|errors?|warnings?)(?:, )?)+)"
                              r" in [\d.]+s[= ]*$", text)
            if match:
                return {"tool": name, "framework": "pytest", "reported_status": match[1][:100],
                        "exit_code": result.get("exit_code")}


class WorkMemory:
    """Rebuild once per generation, then read only newly committed rows."""

    def __init__(self, db, member, turn_id, artifacts):
        self.db, self.member, self.artifacts = db, member, artifacts
        self.turn_id = turn_id
        self.cursor = self.edit = 0
        self.sources = {}
        self.notes = {}
        self.observations = {}

    def refresh(self, completed):
        for row in self.db.execute(f"""
                SELECT r.rowid, r.step, r.name, r.arguments, r.result
                FROM execution_receipts r JOIN turns t ON t.id=r.turn_id
                WHERE r.turn_id IN ({WORK_TURNS}) AND t.role=:role AND r.state='completed'
                AND r.step<=:completed AND r.rowid>:cursor ORDER BY r.rowid
                """, {"turn": self.turn_id, "role": self.member.session_id,
                      "completed": completed, "cursor": self.cursor}):
            self.cursor, step, name, args, raw = row
            envelope = json.loads(raw)
            result = envelope.get("result")
            if not envelope.get("ok") or not isinstance(result, dict):
                continue
            if name == NOTE:
                self.notes[result["topic"]] = {"step": step, **result}
                continue
            if name in FILE_CHANGES and file_changed(name, envelope):
                self.edit = step
            if name not in ("read_artifact", "read_file", "run_command", "run_validation",
                            "verify_package", "get_task", "get_current_work", "get_source", "search_web"):
                continue
            versions = set()
            if name == "read_artifact":
                versions.add(result["version_id"])
            elif name == "run_command":
                raw_args = json.loads(args)
                command = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                if not isinstance(command, dict):
                    continue
                versions.update(command.get("artifact_version_ids", []))
            elif name in ("run_validation", "verify_package"):
                versions.update(i["version_id"] for i in result.get("inputs", []) if i.get("version_id"))
                if package := result.get("package"):
                    versions.add(package["version_id"])
            self.sources.setdefault(step, set()).update(versions)
            if observation := _observation(name, result):
                key = (name, observation.get("framework"), observation.get("mode"), result.get("browser"))
                self.observations[key] = {"step": step, **observation}

    def _readable(self, step):
        if step not in self.sources:
            return False
        try:
            return all(self.member.session_id in self.artifacts.reference_readers(self.member.team_id, version)
                       for version in self.sources[step])
        except ArtifactError:
            return False

    def record(self, raw, step):
        try:
            note = WorkNote.model_validate_json(raw)
        except ValidationError as exc:
            return {"ok": False, "error": "Invalid work note", "errors": validation_feedback(exc, WorkNote)}
        self.refresh(step - 1)
        source = note.source_step or step - 1
        if source >= step or not self._readable(source):
            return {"ok": False, "error": "Cite an earlier readable inspection, command or verification step."}
        content = "\n".join((note.topic, note.finding, note.next_check or ""))
        if message_filter(None, None)(content) != content:
            return {"ok": False, "error": "Omit credentials from work notes."}
        return {"ok": True, "result": {**note.model_dump(exclude_none=True), "source_step": source}}

    def view(self, completed):
        self.refresh(completed)
        # A counter changed on every decision would break prefix caching even
        # when no new finding was recorded.
        view = {}
        if self.edit:
            view["last_edit_step"] = self.edit
        for key, entries, source, limit in (("notes", self.notes, "source_step", 6),
                                            ("observations", self.observations, "step", 6)):
            newest = sorted(entries.values(), key=lambda item: item["step"], reverse=True)
            items = []
            for item in newest:
                if not self._readable(item[source]):
                    continue
                if item[source] < self.edit:
                    item = {**item, "predates_edit": True}
                items.append(item)
                if len(items) == limit:
                    break
            if items:
                view[key] = items
        return view
