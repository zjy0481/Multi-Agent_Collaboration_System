"""Immutable task submissions, decisions, and current acceptance facts."""

import json
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, StrictBool

from .artifacts import ArtifactError, ArtifactNotFound
from .collaboration import CollaborationForbidden, CollaborationInvalid, Command, ObjectId, RequestId, Text, _now
from .local_auth import Principal
from .teams import TeamConflict, TeamNotFound


Positive = Annotated[int, Field(ge=1, strict=True)]
Evidence = Annotated[list[Text], Field(min_length=1, max_length=32)]
Notes = Annotated[list[Text], Field(max_length=32)]
EVIDENCE_SOURCE_UNAVAILABLE = (
    "Evidence source unavailable. In evidence_versions, use other task IDs in this goal as keys "
    "and their exact output version IDs readable by both owner and reviewer as values. "
    "Put this task's result versions in version_ids and describe local checks or earlier-goal inputs in evidence. "
    "Omit evidence_versions if there is no qualifying source."
)


class SubmitResultInput(Command):
    request_id: RequestId
    expected_revision: Positive
    version_ids: Annotated[list[ObjectId], Field(min_length=1, max_length=100)]
    evidence: Evidence
    preview_version_ids: Annotated[list[ObjectId], Field(max_length=100)] = Field(
        default_factory=list, description="Optional subset of version_ids authored by you to share with the requester as previews for this task’s active goal. Omit private evidence and versions that should remain internal.")
    open_issues: Notes = Field(default_factory=list)
    evidence_versions: dict[ObjectId, Annotated[list[ObjectId], Field(min_length=1, max_length=100)]] = Field(
        default_factory=dict, max_length=100,
        description="Optional mapping of other task IDs in the same goal to exact output version IDs "
                    "readable by the owner and reviewer. Omit for your own output, local checks, and earlier goals.")


class ReviewFinding(Command):
    criterion: Positive
    met: StrictBool
    evidence: Text


class ReviewResultInput(Command):
    request_id: RequestId
    expected_revision: Positive
    decision: Literal["approved", "returned"]
    findings: Annotated[list[ReviewFinding], Field(min_length=1, max_length=32)]
    expected: Text | None = None
    recheck_items: Notes = Field(default_factory=list)


class TaskResults:
    def __init__(self, delegation):
        self.delegation = delegation
        self.collaboration = delegation.collaboration
        self.artifacts = delegation.artifacts
        self.db = delegation.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS task_submissions (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                task_revision INTEGER NOT NULL,
                data TEXT NOT NULL,
                FOREIGN KEY (task_id, task_revision) REFERENCES delegation_revisions(task_id, revision)
            );
            CREATE INDEX IF NOT EXISTS task_submissions_task ON task_submissions(task_id);
            CREATE TABLE IF NOT EXISTS task_reviews (
                submission_id TEXT PRIMARY KEY REFERENCES task_submissions(id),
                data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_dependency_basis (
                submission_id TEXT PRIMARY KEY REFERENCES task_submissions(id), outputs TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_ready_notices (
                task_id TEXT NOT NULL, revision INTEGER NOT NULL, basis TEXT NOT NULL,
                PRIMARY KEY(task_id, revision, basis)
            );
            CREATE TABLE IF NOT EXISTS task_superseded_versions (
                task_id TEXT NOT NULL REFERENCES delegation_tasks(id),
                version_id TEXT NOT NULL REFERENCES artifact_versions(version_id),
                PRIMARY KEY (task_id, version_id)
            );
        """)

    @staticmethod
    def _record(row):
        return {**json.loads(row["submission"]), "review": json.loads(row["review"]) if row["review"] else None}

    def _latest(self, task_id, revision=None):
        row = self.db.execute("""
            SELECT s.data AS submission, r.data AS review FROM task_submissions s
            LEFT JOIN task_reviews r ON r.submission_id = s.id
            WHERE s.task_id = ? AND s.task_revision = COALESCE(?, s.task_revision)
            ORDER BY s.rowid DESC LIMIT 1
        """, (task_id, revision)).fetchone()
        return self._record(row) if row else None

    def review_packet(self, actor, task, submission):
        """Build a bounded navigation aid; every statement remains subject to review."""
        def excerpt(value, limit=160):
            return value if len(value) <= limit else value[:limit] + "… [truncated; consult full task]"

        packet = {
            "criteria": [{"number": i, "requirement": excerpt(value)}
                         for i, value in enumerate(task["terms"]["acceptance_criteria"], 1)],
            "versions": [{key: version[key] for key in ("version_id", "artifact_id", "version")}
                         for version in submission["versions"]],
            "submitter_claims": [excerpt(value) for value in submission["evidence"][:8]],
            "claims_omitted": max(0, len(submission["evidence"]) - 8),
            "note": "Submitter claims are not verified; read the exact versions and assess every criterion.",
        }
        previous_id = submission.get("previous_return_id")
        if not previous_id:
            return packet
        rows = self.db.execute("""SELECT s.data AS submission, r.data AS review FROM task_submissions s
            JOIN task_reviews r ON r.submission_id = s.id WHERE s.task_id = ? ORDER BY s.rowid DESC""",
            (task["id"],))
        for row in rows:
            previous = self._record(row)
            if previous["review"]["id"] != previous_id:
                continue
            basis = self.delegation._task(task["team_id"], task["id"], previous["task_revision"])
            if not (self.delegation._can_read(task["team_id"], actor, basis)
                    and self._can_read_versions(task["team_id"], actor, previous)):
                break
            review = previous["review"]
            old = {v["artifact_id"]: v for v in previous["versions"]}
            new = {v["artifact_id"]: v for v in submission["versions"]}
            changes = [{"artifact_id": aid,
                        "previous_version_id": old.get(aid, {}).get("version_id"),
                        "current_version_id": new.get(aid, {}).get("version_id")}
                       for aid in sorted(old.keys() | new.keys())
                       if old.get(aid, {}).get("version_id") != new.get(aid, {}).get("version_id")]
            unmet = [f for f in review["findings"] if not f["met"]]
            packet["previous_return"] = {
                "review_id": review["id"], "submission_id": previous["id"],
                "expected": excerpt(review["expected"] or ""),
                "recheck_items": [excerpt(v) for v in review["recheck_items"][:8]],
                "recheck_items_omitted": max(0, len(review["recheck_items"]) - 8),
                "unmet_findings": [{"criterion": f["criterion"], "evidence": excerpt(f["evidence"])}
                                   for f in unmet[:8]],
                "unmet_findings_omitted": max(0, len(unmet) - 8),
                "version_changes": changes[:16],
                "version_changes_omitted": max(0, len(changes) - 16),
            }
            break
        return packet

    def _stale_inputs(self, task):
        pinned = set(task["terms"]["input_version_ids"])
        if not pinned:
            return []
        rows = self.db.execute("""
            SELECT s.version_id FROM task_superseded_versions s JOIN delegation_tasks t ON s.task_id = t.id
            WHERE t.goal_id = ? AND t.team_id = ? AND t.id <> ?
        """, (task["goal_id"], task["team_id"], task["id"]))
        return sorted(pinned.intersection(row["version_id"] for row in rows))

    def visible_outputs(self, source, actor, versions):
        grants = source["terms"].get("output_grants", {}).get(actor.id, [])
        full = self.delegation._can_read(source["team_id"], actor, source)
        return [v for v in versions if (full or v["source_path"] in grants)
                and actor.session_id in self.artifacts.reference_readers(source["team_id"], v["version_id"])]

    @staticmethod
    def complete_handoff(granted_paths, versions, visible):
        return (len(visible) == len(versions) if granted_paths is None
                else set(granted_paths) <= {version["source_path"] for version in visible})

    def output_grant_readiness(self, task, versions):
        """Every declared recipient needs a readable submitted version at each exact path."""
        grants = task["terms"].get("output_grants") or {}
        if not grants:
            return {"ready": True, "issues": []}
        team = self.collaboration.teams.get(task["team_id"])
        sessions = {m["member_id"]: m["session_id"] for m in team["members"]}
        readers = {}
        for version in versions:
            readers.setdefault(version["source_path"], set()).update(
                self.artifacts.reference_readers(task["team_id"], version["version_id"]))
        missing = sorted({path for paths in grants.values() for path in paths if path not in readers})
        gaps = [{"member_id": member, "path": path}
                for member in sorted(grants) for path in sorted(set(grants[member]))
                if path in readers and sessions.get(member) not in readers[path]]
        issues = []
        if missing:
            shown = ", ".join(missing[:8])
            issues.append({
                "code": "output_grant_path_missing", "paths": missing,
                "message": (
                    f"Missing exact output_grants file paths: {shown}. A directory or archive base name "
                    "cannot substitute for a published file. If the path is wrong or cannot be published as a file, "
                    "ask the Lead for a formal task-revision proposal, confirmations and update_task. "
                    "Otherwise publish the agreed file. "
                    "Do not rename a ZIP to a directory name."
                ),
            })
        if gaps:
            shown = ", ".join(f"{g['member_id']} ({g['path']})" for g in gaps[:8])
            issues.append({
                "code": "output_grant_reader_missing", "reader_gaps": gaps,
                "message": (
                    f"Missing output_grants reader access: {shown}. Use publish_artifact with the "
                    "recipient's session in reader_session_ids for a new version, or ask the Lead "
                    "for a formal task-revision proposal. The platform will not add readers automatically."
                ),
            })
        return {"ready": not issues, "issues": issues}

    def dependency_handoff(self, task, actor):
        outputs, blockers, guidance = {}, {}, {}
        for dependency in task["terms"]["dependency_ids"]:
            source = self.delegation._task(task["team_id"], dependency)
            paths = source["terms"].get("output_grants", {}).get(actor.id)
            if paths is None and not self.delegation._can_read(task["team_id"], actor, source):
                blockers[dependency] = "handoff_unavailable"
                continue
            fact = self.current_acceptance_fact(task["team_id"], task["goal_id"], dependency)
            if fact:
                visible = self.visible_outputs(source, actor, fact["versions"])
                complete = self.complete_handoff(paths, fact["versions"], visible)
                outputs[dependency] = sorted(v["version_id"] for v in visible
                                             if paths is None or v["source_path"] in paths)
                if not complete:
                    blockers[dependency] = "publisher_action_required"
                    guidance[dependency] = ("Ask the dispatcher to compare exact output_grants paths with "
                                            "approved source paths and correct the grant if needed; "
                                            "republish only when reader access is missing.")
                    # Only source-task readers may see approved paths, and only when
                    # the artifact itself is readable. Basenames never authorize access.
                    if paths is not None and self.delegation._can_read(task["team_id"], actor, source):
                        matches = [(grant, v["source_path"]) for grant in paths for v in fact["versions"]
                                   if grant != v["source_path"]
                                   and grant.rsplit("/", 1)[-1] == v["source_path"].rsplit("/", 1)[-1]
                                   and actor.session_id in self.artifacts.reference_readers(
                                       task["team_id"], v["version_id"])]
                        if matches:
                            guidance[dependency] += " Exact path candidates: " + ", ".join(
                                f"{grant} -> {actual}" for grant, actual in sorted(set(matches))[:5]) + "."
            else:
                blockers[dependency] = "awaiting_approval"
        result = {"dependency_outputs": outputs, "dependency_blockers": blockers}
        if guidance:
            result["dependency_guidance"] = guidance
        return result

    def _owner_outputs(self, task):
        if not task["terms"]["dependency_ids"]:
            return {}
        team = self.collaboration.teams.get(task["team_id"])
        owner = next(m for m in team["members"] if m["member_id"] == task["terms"]["owner_id"])
        actor = Principal(owner["member_id"], task["team_id"], owner["session_id"])
        handoff = self.dependency_handoff(task, actor)
        return {dep: versions for dep, versions in handoff["dependency_outputs"].items()
                if dep not in handoff["dependency_blockers"]}

    def validation_dependency_scope(self, task, actor, *, submission_id=None):
        if submission_id is not None:
            # An idempotent retry refers to the original submission basis.
            basis = self.db.execute("SELECT outputs FROM task_dependency_basis WHERE submission_id=?",
                                    (submission_id,)).fetchone()
            return json.loads(basis["outputs"]) if basis else {}, set()
        outputs = self._owner_outputs(task)
        # A task revision can replace or remove a dependency altogether, while
        # its previously approved handoff remains readable as an artifact.
        sources = set(task["terms"]["dependency_ids"])
        history = self.db.execute("SELECT data FROM delegation_revisions WHERE task_id=? AND revision<?",
                                  (task["id"], task["revision"]))
        for row in history:
            sources.update(json.loads(row["data"])["terms"]["dependency_ids"])
        retired = set()
        for source_id in sources:
            current = set(outputs.get(source_id, []))
            # A replacement may have a different artifact ID and path. Its old
            # edition was an input only if this owner had a formal historical handoff.
            rows = self.db.execute("""SELECT s.data AS submission, d.data AS source
                FROM task_submissions s JOIN task_reviews r ON r.submission_id=s.id
                JOIN delegation_revisions d ON d.task_id=s.task_id AND d.revision=s.task_revision
                WHERE s.task_id=? AND json_extract(r.data, '$.decision')='approved'""", (source_id,))
            for row in rows:
                source = json.loads(row["source"])
                paths = source["terms"].get("output_grants", {}).get(actor.id)
                old = [v for v in json.loads(row["submission"])["versions"] if v["version_id"] not in current]
                retired.update(v["version_id"] for v in self.visible_outputs(source, actor, old)
                               if paths is None or v["source_path"] in paths)
        return outputs, retired

    def _dependencies_ready(self, task, submission=None):
        if not task["terms"]["dependency_ids"]:
            return True
        outputs = self._owner_outputs(task)
        if set(task["terms"]["dependency_ids"]) != outputs.keys():
            return False
        if submission is not None:
            basis = self.db.execute("SELECT outputs FROM task_dependency_basis WHERE submission_id=?",
                                    (submission["id"],)).fetchone()
            if basis is None or json.loads(basis["outputs"]) != outputs:
                return False
        return True

    def recheck_action(self, task):
        """Resolve the one decision required by changed inputs from current facts."""
        if self.status(task) != "needs_recheck":
            return None
        latest = self._latest(task["id"], task["revision"])
        if self._stale_inputs(task) or (latest and latest["review"] and latest["review"]["decision"] == "approved"):
            pending = self.db.execute("""
                SELECT 1 FROM delegation_proposals p JOIN delegation_versions v
                ON p.id=v.proposal_id AND p.current_version=v.version
                WHERE p.task_id=? AND json_extract(v.data,'$.base_revision')=?
                  AND json_extract(v.data,'$.status')='open'""", (task["id"], task["revision"])).fetchone()
            if not pending:
                return task["dispatcher_id"], "revise_task"
        elif latest and latest["review"] is None:
            return task["terms"]["reviewer_id"], "return_submission"
        elif latest and self._dependencies_ready(task):
            return task["terms"]["owner_id"], "replace_result"
        return None

    def recheck_context(self, task, actor):
        action = self.recheck_action(task)
        if not action or action[0] != actor.id:
            return None
        latest = self._latest(task["id"], task["revision"])
        context = {"action": action[1]}
        if action[1] == "return_submission":
            if not self._can_read_versions(actor.team_id, actor, latest):
                return None
            context["submission_id"] = latest["id"]
        if action[1] == "replace_result":
            context["dependency_outputs"] = self._owner_outputs(task)
        return context

    def mark_ready_notice(self, task):
        basis = self.collaboration._digest(self._owner_outputs(task))
        row = self.db.execute("INSERT OR IGNORE INTO task_ready_notices VALUES (?, ?, ?)",
                              (task["id"], task["revision"], basis))
        return bool(row.rowcount)

    def _status(self, task, latest, stale):
        if stale:
            return "needs_recheck"
        if not self._dependencies_ready(task, latest):
            return "waiting_dependencies" if latest is None else "needs_recheck"
        if latest is None:
            return "ready" if task["terms"]["dependency_ids"] else task["status"]
        if latest["review"] is None:
            return "pending_review"
        return "accepted" if latest["review"]["decision"] == "approved" else "returned"

    def status(self, task):
        return self._status(task, self._latest(task["id"], task["revision"]), self._stale_inputs(task))

    def _can_read_versions(self, team_id, actor, submission):
        try:
            for source_id, ids in submission.get("evidence_versions", {}).items():
                source = self.delegation._task(team_id, source_id)
                versions = [self.artifacts.reference(team_id, vid) for vid in ids]
                if len(self.visible_outputs(source, actor, versions)) != len(ids):
                    return False
            return all(actor.session_id in self.artifacts.reference_readers(team_id, version["version_id"])
                       for version in submission["versions"])
        except ArtifactNotFound:
            return False

    def event_reference(self, actor, task):
        reference = task.get("result_reference")
        if reference is None:
            return {}
        row = self.db.execute("SELECT data FROM task_submissions WHERE task_id = ? AND id = ?",
                              (task["id"], reference["submission_id"])).fetchone()
        if row and self._can_read_versions(task["team_id"], actor, json.loads(row["data"])):
            return {"result_reference": reference}
        return {}

    def view(self, actor, task, revision):
        team_id, task_id = task["team_id"], task["id"]
        latest = self._latest(task_id, task["revision"])
        stale = self._stale_inputs(task)
        status = self._status(task, latest, stale)
        rows = self.db.execute("""
            SELECT s.data AS submission, r.data AS review FROM task_submissions s
            LEFT JOIN task_reviews r ON r.submission_id = s.id
            WHERE s.task_id = ? ORDER BY s.rowid
        """, (task_id,))
        visible = []
        for row in rows:
            record = self._record(row)
            basis = self.delegation._task(team_id, task_id, record["task_revision"])
            if self.delegation._can_read(team_id, actor, basis) and self._can_read_versions(team_id, actor, record):
                visible.append(record)
        active = revision is None or task["revision"] == self.delegation._task(team_id, task_id)["revision"]
        current_id = latest["id"] if active and latest in visible else None
        readable_reviews = {record["review"]["id"] for record in visible if record["review"] is not None}
        submissions = [record if record["previous_return_id"] in readable_reviews else {**record, "previous_return_id": None}
                       for record in visible if revision is None or record["task_revision"] == revision]
        access = "available" if current_id else "no_current_submission"
        if latest and latest not in visible:
            access = "publisher_action_required"
        return {
            "status": status, **self.dependency_handoff(task, actor),
            "result": {
                "current_submission_id": current_id, "access": access,
                "stale_input_versions": [self._version_view(self.artifacts.reference(team_id, v)) for v in stale],
                "submissions": submissions,
            },
        }

    def current_acceptance(self, team_id, actor, goal_id, task_id):
        """Return usable current acceptance or None; closure checks other blockers in its transaction."""
        try:
            self.collaboration.team(team_id, actor)
            task = self.delegation._visible_task(team_id, actor, task_id)
            if task["goal_id"] != goal_id or self._stale_inputs(task):
                return None
            latest = self._latest(task_id, task["revision"])
            if self._status(task, latest, []) != "accepted" or not self._can_read_versions(team_id, actor, latest):
                return None
            for version in latest["versions"]:
                self.artifacts.resolve(team_id, actor.session_id, version["version_id"])
            return {key: value for key, value in latest.items() if key != "previous_return_id"}
        except (ArtifactError, TeamNotFound):
            return None

    def current_acceptance_fact(self, team_id, goal_id, task_id):
        """Return current acceptance without applying one reader's artifact ACL."""
        try:
            task = self.delegation._task(team_id, task_id)
            if task["goal_id"] != goal_id or self._stale_inputs(task):
                return None
            latest = self._latest(task_id, task["revision"])
            if self._status(task, latest, []) != "accepted":
                return None
            for version in latest["versions"]:
                metadata = self.artifacts.reference(team_id, version["version_id"])
                self.artifacts.resolve(team_id, metadata["author_session_id"], version["version_id"])
            return {key: value for key, value in latest.items() if key != "previous_return_id"}
        except (ArtifactError, TeamNotFound):
            return None

    def _notify(self, task, actor, members, recipients, event_id, kind, text, *, active_recipients=None):
        messages = []
        team_id = task["team_id"]
        for recipient_id in dict.fromkeys(recipients):
            try:
                self.collaboration._message_for(team_id, members[recipient_id], task["source_message_id"])
            except TeamNotFound:
                continue
            messages.append(self.delegation._notify(
                team_id, actor, event_id, recipient=recipient_id, targets=[members[recipient_id].session_id],
                text=text, mentions=[], purpose=kind,
                completed_targets=([members[recipient_id].session_id]
                                   if active_recipients is not None and recipient_id not in active_recipients else ()),
            ))
        return messages

    def _event(self, task, status, kind, **reference):
        record = {**task, "status": status}
        if reference:
            record["result_reference"] = reference
        return self.delegation._emit(task["team_id"], kind, record)

    def dependency_snapshot(self, task, retired=()):
        """Capture dependent state before a change, including transitive dependents."""
        rows = self.db.execute(
            "SELECT r.data FROM delegation_tasks t JOIN delegation_revisions r "
            "ON r.task_id=t.id AND r.revision=t.revision WHERE t.team_id=? AND t.goal_id=? ORDER BY t.rowid",
            (task["team_id"], task["goal_id"])).fetchall()
        records = {item["id"]: item for item in (json.loads(row["data"]) for row in rows)}
        reverse = {}
        seeds = {task["id"]}
        for other in records.values():
            for source in other["terms"]["dependency_ids"]:
                reverse.setdefault(source, set()).add(other["id"])
            if set(retired).intersection(other["terms"]["input_version_ids"]):
                seeds.add(other["id"])
        pending, affected = list(seeds), seeds - {task["id"]}
        while pending:
            for child in reverse.get(pending.pop(), ()):
                if child not in affected and child != task["id"]:
                    affected.add(child)
                    pending.append(child)
        result = {}
        for task_id in records.keys() & affected:
            other = records[task_id]
            result[task_id] = (self.status(other), self._owner_outputs(other))
        return result

    def notify_dependency_changes(self, task, before, actor, members):
        for task_id, (old_status, old_outputs) in before.items():
            downstream = self.delegation._task(task["team_id"], task_id)
            latest = self._latest(task_id, downstream["revision"])
            if self.status(downstream) != "needs_recheck":
                continue
            if old_status == "needs_recheck" and old_outputs == self._owner_outputs(downstream):
                continue
            event_id = self._event(downstream, "needs_recheck", "task.needs_recheck")
            action = self.recheck_action(downstream)
            active = {action[0]} if action else set()
            text = {
                "revise_task": "前置任务已变化，请检查交接并协调修订，再重新提交和审查。",
                "return_submission": "前置任务已变化，请审核人核对并退回已有提交，交由负责人更新。",
                "replace_result": "前置任务已变化，请负责人核对最新交接并重新提交。",
            }.get(action[1] if action else None, "等待前置任务完成复核。")
            lead = self.collaboration.teams.get(task["team_id"])["lead_member_id"]
            recipients = [downstream["terms"]["owner_id"], downstream["terms"]["reviewer_id"],
                          downstream["dispatcher_id"], lead]
            recipients = [mid for mid in recipients if self.delegation._can_read(task["team_id"], members[mid], downstream)]
            sender = actor if self.delegation._can_read(task["team_id"], actor, downstream) else members[downstream["dispatcher_id"]]
            self._notify(downstream, sender, members, recipients, event_id, "task.needs_recheck", text,
                         active_recipients=active)

    def _invalidate(self, task, retired):
        if not retired:
            return
        for version_id in sorted(retired):
            self.db.execute("INSERT OR IGNORE INTO task_superseded_versions VALUES (?, ?)", (task["id"], version_id))

    def _versions(self, team_id, actor, reviewer, version_ids):
        versions = []
        for version_id in sorted(set(version_ids)):
            try:
                version = self.artifacts.reference(team_id, version_id)
                readers = {version["author_session_id"], *version["reader_session_ids"]}
                if actor.session_id not in readers:
                    raise ArtifactNotFound("Artifact not visible")
            except ArtifactNotFound as exc:
                raise TeamNotFound("Result version not found") from exc
            if reviewer.session_id not in readers:
                raise CollaborationForbidden("The designated reviewer cannot read a result version")
            versions.append(self._version_view(version))
        if len({version['artifact_id'] for version in versions}) != len(versions):
            raise CollaborationInvalid("Choose one version of each artifact")
        return versions

    @staticmethod
    def _version_view(version):
        return {**{key: version[key] for key in ("version_id", "artifact_id", "version", "source_path", "sha256")},
                "download_url": f"/v1/artifacts/{version['artifact_id']}/versions/{version['version']}"}

    def evidence_conflicts(self, task, submission, actor):
        conflicts = []
        for source_id, cited in submission.get("evidence_versions", {}).items():
            source = self.delegation._task(task["team_id"], source_id)
            current = self.current_acceptance_fact(task["team_id"], task["goal_id"], source_id)
            if current is None:
                conflicts.append("Evidence source needs current approval")
                continue
            missing = set(cited) - {v["version_id"] for v in current["versions"]}
            if missing:
                if self._can_read_versions(task["team_id"], actor, submission):
                    visible = [v["version_id"] for v in self.visible_outputs(source, actor, current["versions"])]
                    conflicts.append(f"Cited {sorted(missing)}; current approved versions {visible}")
                else:
                    conflicts.append("Evidence edition requires publisher action")
        return conflicts

    def _submit(self, task, actor, members, lead, body, *, validation_facts=None):
        if task["terms"].get("verification") == "tests":
            dependencies = set(task["terms"]["dependency_ids"])
            if not validation_facts or not dependencies <= body.evidence_versions.keys():
                raise CollaborationInvalid(
                    "This task requires host validation. Use submit_with_evidence with passing test receipts "
                    "and cite the exact tested inputs in evidence_versions for every dependency.")
        latest = self._latest(task["id"])
        review = latest["review"] if latest else None
        previous_ids = {version["version_id"] for version in latest["versions"]} if latest else set()
        new_ids = set(body.version_ids)
        if latest and latest["task_revision"] == task["revision"]:
            if review is None or review["decision"] != "returned":
                raise TeamConflict("Only a returned submission can be replaced on the same task revision")
        if review and review["decision"] == "returned" and not new_ids - previous_ids:
            raise TeamConflict("A replacement must include a new result version")
        retired = self.db.execute("SELECT version_id FROM task_superseded_versions WHERE task_id = ?", (task["id"],))
        if new_ids.intersection(row["version_id"] for row in retired):
            raise TeamConflict("A superseded result version cannot become current again")
        reviewer_id = task["terms"]["reviewer_id"]
        versions = self._versions(task["team_id"], actor, members[reviewer_id], body.version_ids)
        grants = self.output_grant_readiness(task, versions)
        if not grants["ready"]:
            raise TeamConflict(" ".join(issue["message"] for issue in grants["issues"]))
        kind = "task.submitted"
        submission_id = uuid4().hex
        record = {"id": submission_id, "task_id": task["id"], "task_revision": task["revision"],
                  "owner_id": actor.id, "created_at": _now(), "versions": versions,
                  "evidence": body.evidence, "open_issues": body.open_issues,
                  "previous_return_id": review["id"] if review and review["decision"] == "returned" else None}
        # Only the host's receipt verifier supplies these. Member-authored prose
        # and the public SubmitResultInput schema cannot assert a trusted result.
        if validation_facts:
            record["validation_facts"] = validation_facts
        if body.evidence_versions:
            for source_id in body.evidence_versions:
                try:
                    source = self.delegation._task(task["team_id"], source_id)
                except TeamNotFound:
                    raise TeamNotFound(EVIDENCE_SOURCE_UNAVAILABLE) from None
                if source_id == task["id"] or source["goal_id"] != task["goal_id"]:
                    raise TeamNotFound(EVIDENCE_SOURCE_UNAVAILABLE)
            record["evidence_versions"] = body.evidence_versions
            if not all(self._can_read_versions(task["team_id"], reader, record) for reader in (actor, members[reviewer_id])):
                raise TeamNotFound(EVIDENCE_SOURCE_UNAVAILABLE)
            conflicts = self.evidence_conflicts(task, record, actor)
            if conflicts:
                raise TeamConflict("Evidence version mismatch: " + "; ".join(conflicts) +
                                   ". Keep the draft and use check_task_handoff to get current approved outputs "
                                   "before submitting again.")
        preview_ids = sorted(set(body.preview_version_ids))
        if not set(preview_ids) <= new_ids:
            raise CollaborationInvalid("preview_version_ids must be a subset of version_ids")
        if preview_ids:
            try:
                publish_preview, _ = self.collaboration.goal_lifecycle.operator_preview_publisher(
                    task["team_id"], actor.session_id, task["source_message_id"])
                for version_id in preview_ids:
                    publish_preview(version_id)
            except ArtifactError as exc:
                raise CollaborationInvalid(str(exc)) from exc
        dependency_before = self.dependency_snapshot(task, previous_ids - new_ids) if previous_ids - new_ids else {}
        event_id = self._event(task, "pending_review", kind, submission_id=submission_id)
        record["event_id"] = event_id
        self.db.execute("INSERT INTO task_submissions VALUES (?, ?, ?, ?)",
                        (record["id"], task["id"], task["revision"], json.dumps(record)))
        if task["terms"]["dependency_ids"]:
            self.db.execute("INSERT INTO task_dependency_basis VALUES (?, ?)",
                            (submission_id, json.dumps(self._owner_outputs(task), sort_keys=True)))
        notifications = self._notify(task, actor, members, (reviewer_id, lead, task["dispatcher_id"]),
                                     event_id, kind, "任务结果已提交")
        self._invalidate(task, previous_ids - new_ids)
        self.notify_dependency_changes(task, dependency_before, actor, members)
        receipt = {"submission_id": record["id"], "event_id": event_id, "notification_message_ids": notifications,
                   "preview_version_ids": preview_ids}
        agreement = self.collaboration.goal_lifecycle._acceptance(task["goal_id"])
        if agreement and any(item["task_id"] == task["id"] for item in agreement["required_deliveries"]):
            receipt["handoff"] = "ready" if self._can_read_versions(task["team_id"], members[lead], record) else "lead_access_required"
        return receipt

    def _review(self, task, actor, members, lead, submission_id, body):
        latest = self._latest(task["id"], task["revision"])
        if latest is None or latest["id"] != submission_id or latest["review"] is not None:
            raise TeamConflict("The submission is no longer pending review")
        if not self._can_read_versions(task["team_id"], actor, latest):
            raise TeamNotFound("Result version not found")
        criteria = task["terms"]["acceptance_criteria"]
        findings = sorted(body.findings, key=lambda finding: finding.criterion)
        if [finding.criterion for finding in findings] != list(range(1, len(criteria) + 1)):
            raise CollaborationInvalid("Provide exactly one finding for each acceptance criterion")
        all_met = all(finding.met for finding in findings)
        if body.decision == "returned":
            if all_met or not body.expected or not body.recheck_items:
                raise CollaborationInvalid("A return requires an evidenced gap, expectations, and recheck items")
        elif not all_met or body.expected is not None or body.recheck_items:
            raise CollaborationInvalid("Approval requires all criteria to pass and no return instructions")
        approved = body.decision == "approved"
        if approved:
            try:
                for version in latest["versions"]:
                    self.artifacts.resolve(task["team_id"], actor.session_id, version["version_id"])
            except ArtifactError as exc:
                raise TeamConflict("Result artifact is unavailable or damaged; return the submission and publish a new version") from exc
            conflicts = self.evidence_conflicts(task, latest, actor)
            if conflicts:
                raise TeamConflict("Evidence version mismatch: " + "; ".join(conflicts))
        before = self.dependency_snapshot(task) if approved else {}
        kind = "task.approved" if approved else "task.returned"
        review_id = uuid4().hex
        event_id = self._event(task, "accepted" if approved else "returned", kind,
                               submission_id=submission_id, review_id=review_id)
        record = {"id": review_id, "submission_id": submission_id, "reviewer_id": actor.id, "event_id": event_id,
                  "created_at": _now(), "decision": body.decision, "expected": body.expected,
                  "recheck_items": body.recheck_items,
                  "findings": [{**finding.model_dump(), "requirement": criteria[finding.criterion - 1]}
                               for finding in findings]}
        self.db.execute("INSERT INTO task_reviews VALUES (?, ?)", (submission_id, json.dumps(record)))
        notifications = self._notify(task, actor, members, (task["terms"]["owner_id"], lead, task["dispatcher_id"]),
                                     event_id, kind, "任务审查通过" if approved else "任务审查退回")
        if approved:
            self.notify_dependency_changes(task, before, actor, members)
            for downstream_id in before:
                downstream = self.delegation._task(task["team_id"], downstream_id)
                if (task["id"] not in downstream["terms"]["dependency_ids"]
                        or self._latest(downstream["id"], downstream["revision"]) is not None
                        or self.status(downstream) != "ready"):
                    continue
                owner = members[downstream["terms"]["owner_id"]]
                try:
                    for version_id in downstream["terms"]["input_version_ids"]:
                        self.artifacts.resolve(task["team_id"], owner.session_id, version_id)
                except ArtifactError:
                    continue
                if not self.mark_ready_notice(downstream):
                    continue
                ready_event = self._event(downstream, "ready", "task.ready")
                self._notify(downstream, actor, members, [owner.id], ready_event, "task.ready", "前置任务已通过，任务可以继续")
        return {"submission_id": submission_id, "review_id": record["id"], "event_id": event_id,
                "notification_message_ids": notifications}

    def command(self, team_id, actor, task_id, body, *, submission_id=None, validation_facts=None,
                verify_validation=None, on_receipt=None):
        reviewing = isinstance(body, ReviewResultInput)
        operation = "review_result" if reviewing else "submit_result"
        key = (team_id, actor.id, operation, body.request_id)
        payload = body.model_dump(exclude={"request_id"})
        if validation_facts:
            payload["validation_facts"] = validation_facts
        if not payload.get("preview_version_ids"):
            payload.pop("preview_version_ids", None)
        if not payload.get("evidence_versions"):
            payload.pop("evidence_versions", None)
        digest = self.collaboration._digest({"task_id": task_id, "submission_id": submission_id, "body": payload})
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            team = self.collaboration.team(team_id, actor)
            members = {item["member_id"]: Principal(item["member_id"], team_id, item["session_id"])
                       for item in team["members"]}
            if members.get(actor.id) != actor:
                raise CollaborationForbidden("A formal member is required")
            task = self.delegation._visible_task(team_id, actor, task_id)
            replay = self.collaboration._replay(key, digest)
            if replay is not None:
                if on_receipt:
                    on_receipt(replay)
                return replay
            role = "reviewer_id" if reviewing else "owner_id"
            if actor.id != task["terms"][role]:
                raise CollaborationForbidden("Only the designated reviewer may review" if reviewing else
                                             "Only the current owner may submit")
            self.delegation._goal(team_id, actor, task["goal_id"], active=True)
            if body.expected_revision != task["revision"]:
                raise TeamConflict("Task revision changed")
            if self._stale_inputs(task):
                raise TeamConflict("Task inputs require rechecking before submitting or reviewing")
            pending = self._latest(task_id, task["revision"]) if reviewing else None
            if (not reviewing or body.decision == "approved") and not self._dependencies_ready(task, pending):
                raise TeamConflict("Upstream dependencies need current approval and readable granted outputs. "
                                   "For a submission with a missing or changed dependency basis, return it for recheck.")
            if reviewing:
                receipt = self._review(task, actor, members, team["lead_member_id"], submission_id, body)
            else:
                if verify_validation is not None and verify_validation(task) != validation_facts:
                    raise CollaborationInvalid("Validation receipts changed before submission; prepare the delivery again")
                receipt = self._submit(task, actor, members, team["lead_member_id"], body,
                                       validation_facts=validation_facts)
            self.collaboration._save_receipt(key, digest, receipt)
            if on_receipt:
                on_receipt(receipt)
            return receipt
