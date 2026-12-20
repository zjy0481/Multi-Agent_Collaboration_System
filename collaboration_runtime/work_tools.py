"""Permission-filtered current work and exact delivery operations."""

import hashlib
import json
import re
from typing import Annotated

from pydantic import Field

from .artifacts import ArtifactError, ArtifactNotFound
from .collaboration import CollaborationForbidden, CollaborationInvalid, Command, ObjectId, Text
from .delegation import DelegationConflict
from .journal import WORK_TURNS
from .local_auth import Principal
from .task_results import EVIDENCE_SOURCE_UNAVAILABLE, Notes, Positive, SubmitResultInput
from .teams import TeamNotFound


HANDOFF_HINT = ("Output grants can allow files without upstream task details. Call get_current_work on your own task "
                "for authorized inputs and version_id values, or list_delegation for visible tasks. Call "
                "check_task_handoff with upstream_task_id and omit member_ids to check yourself. Repeating this "
                "query will not change permissions. If publisher_action_required, notify the dispatcher or Lead.")


class CurrentWorkInput(Command):
    task_id: ObjectId | None = None
    goal_id: ObjectId | None = None
    limit: Annotated[int, Field(ge=1, le=50, strict=True)] = 20


class DeliveryInput(Command):
    task_id: ObjectId
    expected_revision: Positive
    version_ids: Annotated[list[ObjectId], Field(min_length=1, max_length=100)]
    evidence: Annotated[list[Text], Field(max_length=32)] = Field(default_factory=list,
        description="Your evidence for the result, including observed checks and any limitations.")
    evidence_versions: dict[ObjectId, Annotated[list[ObjectId], Field(min_length=1, max_length=100)]] = Field(
        default_factory=dict, max_length=100,
        description="Exact current approved outputs of other tasks in this goal, readable by both owner and reviewer.")
    open_issues: Notes = Field(default_factory=list)
    preview_version_ids: Annotated[list[ObjectId], Field(max_length=100)] = Field(default_factory=list,
        description="Optional explicit subset of your own result versions to share with the requester.")
    verification_receipt_ids: Annotated[list[ObjectId], Field(max_length=100)] = Field(default_factory=list,
        description="Completed host test receipt IDs (turn_id:step:position) returned by run_validation or verify_package. Each must belong to you, pass its declared assertions and cover an exact result version or an explicitly cited approved dependency version.")


WORK_TOOLS = {
    "get_current_work": (CurrentWorkInput, "Find your current formal owner or reviewer work, with exact inputs and available next actions. Use an optional task_id to inspect your own task and check_task_handoff without member_ids for authorized upstream output access."),
    "prepare_delivery": (DeliveryInput, "Read-only preflight of exact published versions for your current task revision. Resolve issues and inspect evidence candidates before submitting; optional evidence versions are never invented or shared."),
    "submit_with_evidence": (DeliveryInput, "Submit exact published versions and explicit evidence for your current task revision with a stable host request key. Successful submission is pending the designated review."),
}


def _excerpt(value, limit=160):
    return value if len(value) <= limit else value[:limit] + "… [consult full task]"


def _issue(code, message):
    return {"code": code, "message": message}


class WorkTools:
    def __init__(self, delegation):
        self.delegation = delegation
        self.results = delegation.results
        self.artifacts = delegation.artifacts
        self.db = delegation.db

    def execute(self, actor, name, args, *, on_task_result=None):
        if name == "get_current_work":
            return self.current_work(actor, args)
        if name == "prepare_delivery":
            return self.prepare(actor, args)
        return self.submit(actor, args, on_receipt=on_task_result)

    @staticmethod
    def _role(actor, task):
        if task["terms"]["owner_id"] == actor.id:
            return "owner"
        if task["terms"]["reviewer_id"] == actor.id:
            return "reviewer"
        return None

    def current_work(self, actor, args, *, return_budget=0):
        service = self.delegation
        team_id = actor.team_id
        service.collaboration.team(team_id, actor)
        if args.task_id is not None:
            task = service._visible_task(team_id, actor, args.task_id)
            if not self._role(actor, task) or (args.goal_id is not None and task["goal_id"] != args.goal_id):
                raise TeamNotFound("Task not found")
            goal, _ = service._goal(team_id, actor, task["goal_id"])
            return {"tasks": [self._work_item(actor, task, goal, return_budget=return_budget)], "truncated": False}

        if args.goal_id is not None:
            service._goal(team_id, actor, args.goal_id)
        goals = {goal["id"]: goal for goal in service.active_goals(team_id, actor)}
        listing = self.db.execute("""SELECT r.data FROM delegation_tasks t JOIN delegation_revisions r
            ON r.task_id=t.id AND r.revision=t.revision WHERE t.team_id=? ORDER BY t.rowid DESC""",
            (team_id,))
        tasks = []
        for row in listing:
            task = json.loads(row["data"])
            goal = goals.get(task["goal_id"])
            if (goal is None or (args.goal_id is not None and task["goal_id"] != args.goal_id)
                    or not self._role(actor, task) or not service._can_read(team_id, actor, task)):
                continue
            if len(tasks) == args.limit:
                return {"tasks": tasks, "truncated": True}
            tasks.append(self._work_item(actor, task, goal))
        return {"tasks": tasks, "truncated": False}

    def _input_manifest(self, actor, task, handoff, stale):
        pinned = set(task["terms"]["input_version_ids"])
        upstream = {}
        for dependency, versions in handoff["dependency_outputs"].items():
            for version_id in versions:
                upstream.setdefault(version_id, []).append(dependency)
        inputs = []
        for version_id in sorted(pinned | upstream.keys()):
            item = {"version_id": version_id, "pinned": version_id in pinned,
                    "dependency_ids": sorted(upstream.get(version_id, [])), "stale": version_id in stale}
            try:
                metadata = self.artifacts.reference(actor.team_id, version_id)
                if actor.session_id not in {metadata["author_session_id"], *metadata["reader_session_ids"]}:
                    raise ArtifactNotFound("Artifact version not found")
                item.update({key: metadata[key] for key in ("artifact_id", "version", "source_path", "sha256")})
                item["path"] = f"/inputs/{version_id}/artifact"
                item["availability"] = "published"
            except ArtifactError:
                item["availability"] = "unavailable"
            inputs.append(item)
        return inputs

    def _work_item(self, actor, task, goal, *, return_budget=0):
        terms = task["terms"]
        role = self._role(actor, task)
        latest = self.results._latest(task["id"], task["revision"])
        stale = self.results._stale_inputs(task)
        status = self.results._status(task, latest, stale)
        handoff = self.results.dependency_handoff(task, actor)
        readable_submission = latest is not None and self.results._can_read_versions(actor.team_id, actor, latest)
        item = {"task_id": task["id"], "goal_id": task["goal_id"], "revision": task["revision"],
                "goal_revision": goal["revision"], "goal_status": goal["status"], "status": status, "role": role,
                "owner_id": terms["owner_id"], "reviewer_id": terms["reviewer_id"],
                "deliverables": [_excerpt(value) for value in terms["deliverables"]],
                "criteria": [{"number": number, "requirement": _excerpt(value)}
                             for number, value in enumerate(terms["acceptance_criteria"], 1)],
                **handoff, "stale_input_version_ids": stale,
                "inputs": self._input_manifest(actor, task, handoff, stale),
                "submission_id": latest["id"] if readable_submission else None,
                "next_actions": []}
        if readable_submission and role == "reviewer" and latest["review"] is None:
            item["review_packet"] = self.results.review_packet(actor, task, latest)
        if readable_submission and latest["review"] and latest["review"]["decision"] == "returned":
            review = latest["review"]
            # Keep the ordinary tool's short preview. A pinned decision can
            # include the full instructions when their combined size fits.
            expected = review["expected"] or ""
            checks = review["recheck_items"]
            fits = len(expected) + sum(map(len, checks)) <= return_budget
            item["return_instructions"] = {
                "review_id": review["id"], "expected": expected if fits else _excerpt(expected),
                "recheck_items": checks if fits else [_excerpt(value) for value in checks],
                "unmet_criteria": [f["criterion"] for f in review["findings"] if not f["met"]],
            }
        if goal["status"] != "active":
            return item
        if handoff["dependency_blockers"]:
            item["next_actions"].append("check_task_handoff")
        if stale:
            item["guidance"] = "Pinned inputs changed. Coordinate a task revision with the dispatcher."
        elif role == "owner" and status in {"ready", "returned"}:
            item["next_actions"].extend(["prepare_delivery", "submit_with_evidence"])
        elif (role == "owner" and status == "needs_recheck" and latest is not None and latest["review"]
              and latest["review"]["decision"] == "returned" and self.results._dependencies_ready(task)):
            item["next_actions"].extend(["prepare_delivery", "submit_with_evidence"])
        elif role == "reviewer" and readable_submission and latest["review"] is None:
            item["next_actions"].append("review_result")
            item["review_decisions"] = (["approved", "returned"] if self.results._dependencies_ready(task, latest)
                                        else ["returned"])
        elif role == "reviewer" and latest is not None and not readable_submission:
            item["guidance"] = "Ask the publisher and dispatcher to arrange access to the current result."
        elif status == "needs_recheck":
            item["guidance"] = "Check the dependency handoff and coordinate the next task revision or review."
        return item

    def _owner_task(self, actor, task_id):
        team = self.delegation.collaboration.team(actor.team_id, actor)
        task = self.delegation._visible_task(actor.team_id, actor, task_id)
        if actor.id != task["terms"]["owner_id"]:
            raise CollaborationForbidden("Only the current owner may submit")
        reviewer = next(member for member in team["members"] if member["member_id"] == task["terms"]["reviewer_id"])
        return task, Principal(reviewer["member_id"], actor.team_id, reviewer["session_id"])

    def published_versions(self, actor, reviewer_session, turn_id, completed=None):
        """Newest publication per path and artifact. Followups use just this turn, decisions the resumed action."""
        rows = self.db.execute(f"""
            SELECT v.source_path,v.artifact_id,v.version_id,v.reader_session_ids
            FROM execution_receipts r JOIN artifact_versions v ON v.version_id=json_extract(r.result,'$.result.version_id')
            JOIN turns t ON t.id=r.turn_id
            WHERE r.name='publish_artifact' AND r.state='completed' AND json_extract(r.result,'$.ok')=1
                AND r.turn_id IN ({WORK_TURNS}) AND t.role=:actor AND v.author_session_id=:actor AND v.team_id=:team
                AND (:completed IS NOT NULL OR r.turn_id=:turn)
                AND (:completed IS NULL OR r.turn_id!=:turn OR r.step<=:completed)
            ORDER BY r.rowid DESC LIMIT 24""",
            {"turn": turn_id, "completed": completed, "actor": actor.session_id, "team": actor.team_id})
        versions, paths, artifacts = [], set(), set()
        for path, artifact, version, readers in rows:
            if path in paths or artifact in artifacts:
                continue
            paths.add(path)
            artifacts.add(artifact)
            if reviewer_session in json.loads(readers):
                versions.append({"path": path, "version_id": version})
        return versions

    def _export_statuses(self, actor, turn_id, completed):
        """Last recorded export outcome per path, independent of whether the test passed."""
        rows = self.db.execute(f"""
            SELECT json_extract(r.result,'$.result.exports') FROM execution_receipts r
            JOIN turns t ON t.id=r.turn_id WHERE t.role=:actor AND r.turn_id IN ({WORK_TURNS})
            AND (r.turn_id!=:turn OR r.step<=:completed) AND r.name='run_validation' AND r.state='completed'
            AND json_extract(r.result,'$.ok')=1 AND json_type(r.result,'$.result.exports')='array'
            ORDER BY r.rowid DESC LIMIT 8""", {"turn": turn_id, "completed": completed, "actor": actor.session_id})
        latest = {}
        for row in rows:
            for item in json.loads(row[0]):
                latest.setdefault(item["path"], item["status"])
        return [{"path": path, "status": status} for path, status in latest.items()]

    def decision_snapshot(self, actor, delivery, turn_id, completed, context_chars):
        """Refresh small, permission-filtered facts for the owner without rewriting model history."""
        task, reviewer = self._owner_task(actor, delivery["id"])
        if task["goal_id"] != delivery["goal_id"]:
            raise TeamNotFound("Task not found")
        goal, _ = self.delegation._goal(actor.team_id, actor, task["goal_id"])
        item = self._work_item(actor, task, goal, return_budget=context_chars // 4)
        view = {key: item[key] for key in ("task_id", "revision", "status", "submission_id", "return_instructions",
                                           "guidance", "next_actions") if key in item}
        if item["revision"] != delivery["revision"] or goal["status"] != "active":
            return view
        inputs = [{"source_path": entry["source_path"], "version_id": entry["version_id"]}
                  for entry in item["inputs"] if entry["availability"] == "published" and not entry["stale"]]
        published = self.published_versions(actor, reviewer.session_id, turn_id, completed)
        checks = []
        if (task["terms"].get("verification") == "tests" and not item["stale_input_version_ids"]
                and not item["dependency_blockers"]):
            checks = self.candidate_test_receipts(actor, task, reviewer, turn_id=turn_id, completed=completed,
                                                  publications=published)
        exports = self._export_statuses(actor, turn_id, completed)
        # Keep whole usable entries only. Full inputs and publications remain available through tools.
        remaining = min(6000, context_chars // 12)
        for name, rows in (("test_receipts", checks), ("inputs", inputs), ("exports", exports),
                           ("published_versions", published)):
            for row in rows:
                cost = len(json.dumps(row, ensure_ascii=False)) + 2
                if cost > remaining:
                    view["snapshot_truncated"] = True
                    break
                view.setdefault(name, []).append(row)
                remaining -= cost
        return view

    def _delivery_arguments(self, args):
        arguments = args.model_dump()
        for field in ("version_ids", "preview_version_ids", "verification_receipt_ids"):
            arguments[field] = sorted(set(arguments[field]))
        arguments["evidence_versions"] = {source: sorted(set(versions))
                                         for source, versions in sorted(arguments["evidence_versions"].items())}
        identity = {key: arguments[key] for key in ("task_id", "expected_revision", "version_ids", "evidence_versions")}
        if arguments["verification_receipt_ids"]:
            identity["verification_receipt_ids"] = arguments["verification_receipt_ids"]
        request_id = "work-delivery:" + self.delegation.collaboration._digest(identity)
        return arguments, request_id

    def _result_versions(self, actor, reviewer, version_ids, issues):
        try:
            versions = self.results._versions(actor.team_id, actor, reviewer, version_ids)
        except TeamNotFound:
            issues.append(_issue("result_version_unavailable", "Result version not found. Use an exact readable published version ID."))
        except CollaborationForbidden:
            issues.append(_issue("reviewer_access_required", "The designated reviewer cannot read a result version. Ask the publisher to arrange sharing."))
        except CollaborationInvalid as exc:
            issues.append(_issue("invalid_result_versions", str(exc)))
        else:
            for version in versions:
                try:
                    self.artifacts.resolve(actor.team_id, actor.session_id, version["version_id"])
                except ArtifactError:
                    issues.append(_issue("result_integrity_failed", "A result artifact is unavailable or damaged. Publish a valid new version."))
                    break
            return versions
        return []

    def _evidence_candidates(self, task, reviewer, handoff):
        candidates = {}
        for source_id, ids in handoff["dependency_outputs"].items():
            source = self.delegation._task(task["team_id"], source_id)
            versions = [self.artifacts.reference(task["team_id"], vid) for vid in ids]
            visible = self.results.visible_outputs(source, reviewer, versions)
            if visible:
                candidates[source_id] = sorted(version["version_id"] for version in visible)
        return candidates

    def _check_evidence(self, task, actor, reviewer, evidence_versions, issues):
        if not evidence_versions:
            return
        record = {"evidence_versions": evidence_versions, "versions": []}
        try:
            for source_id in evidence_versions:
                source = self.delegation._task(task["team_id"], source_id)
                if source_id == task["id"] or source["goal_id"] != task["goal_id"]:
                    raise TeamNotFound(EVIDENCE_SOURCE_UNAVAILABLE)
            if not all(self.results._can_read_versions(task["team_id"], reader, record)
                       for reader in (actor, reviewer)):
                raise TeamNotFound(EVIDENCE_SOURCE_UNAVAILABLE)
        except TeamNotFound:
            issues.append(_issue("evidence_source_unavailable", EVIDENCE_SOURCE_UNAVAILABLE))
            return
        if self.results.evidence_conflicts(task, record, actor):
            issues.append(_issue("evidence_version_mismatch",
                                 "Evidence must cite current approved output versions. Recheck your upstream handoff."))

    def prepare(self, actor, args):
        task, reviewer = self._owner_task(actor, args.task_id)
        arguments, request_id = self._delivery_arguments(args)
        issues = []
        goal, _ = self.delegation._goal(actor.team_id, actor, task["goal_id"])
        if goal["status"] != "active":
            issues.append(_issue("goal_inactive", "Goal is no longer active."))
        if args.expected_revision != task["revision"]:
            issues.append(_issue("revision_changed", "Task revision changed. Read get_current_work before preparing again."))
        if not args.evidence:
            issues.append(_issue("missing_evidence", "Provide observed evidence for the result."))
        verified = self._verification_receipts(actor, task, arguments, issues)
        stale = self.results._stale_inputs(task)
        if stale:
            issues.append(_issue("stale_inputs", "Pinned task inputs require rechecking and revision."))
        for version_id in task["terms"]["input_version_ids"]:
            try:
                self.artifacts.resolve(actor.team_id, actor.session_id, version_id)
            except ArtifactError:
                issues.append(_issue("input_integrity_failed", "A pinned input is unavailable or damaged. Coordinate with its publisher."))
                break
        handoff = self.results.dependency_handoff(task, actor)
        if handoff["dependency_blockers"]:
            issues.append(_issue("dependencies_not_ready", "Upstream dependencies need current approval and readable granted outputs."))
        latest = self.results._latest(task["id"])
        review = latest["review"] if latest else None
        if latest and latest["task_revision"] == task["revision"] and (review is None or review["decision"] != "returned"):
            issues.append(_issue("submission_already_exists", "Only a returned submission can be replaced on the same revision."))
        if review and review["decision"] == "returned":
            previous_ids = {version["version_id"] for version in latest["versions"]}
            if not set(args.version_ids) - previous_ids:
                issues.append(_issue("replacement_needs_new_version", "A replacement must include a new result version."))
        retired = self.db.execute("SELECT version_id FROM task_superseded_versions WHERE task_id=?", (task["id"],))
        if set(args.version_ids).intersection(row["version_id"] for row in retired):
            issues.append(_issue("superseded_result_version", "A superseded result version cannot become current again."))
        versions = self._result_versions(actor, reviewer, arguments["version_ids"], issues)
        if versions:
            issues.extend(self.results.output_grant_readiness(task, versions)["issues"])
        candidates = self._evidence_candidates(task, reviewer, handoff)
        self._check_evidence(task, actor, reviewer, arguments["evidence_versions"], issues)
        self._check_preview(task, actor, arguments, versions, issues)
        evidence_gaps = []
        for source in task["terms"]["dependency_ids"]:
            if source not in candidates:
                evidence_gaps.append({"dependency_id": source, "code": "joint_dependency_evidence_unavailable"})
            elif not arguments["evidence_versions"].get(source):
                evidence_gaps.append({"dependency_id": source, "code": "dependency_evidence_not_cited"})
        return {"task_id": task["id"], "revision": task["revision"], "status": self.results.status(task),
                "ready": not issues, "issues": issues, **handoff, "versions": versions,
                "evidence_candidates": candidates, "evidence_gaps": evidence_gaps,
                "verified_receipts": verified,
                "request_id": request_id, "submit_arguments": arguments if not issues else None}

    def _check_preview(self, task, actor, arguments, versions, issues):
        preview_ids = set(arguments["preview_version_ids"])
        if not preview_ids:
            return
        if not preview_ids <= set(arguments["version_ids"]):
            issues.append(_issue("invalid_preview_versions", "preview_version_ids must be a subset of version_ids."))
            return
        if not versions:
            return
        try:
            for version_id in sorted(preview_ids):
                metadata = self.artifacts.reference(actor.team_id, version_id)
                if metadata["author_session_id"] != actor.session_id:
                    raise ArtifactError("Only the author may share this preview")
            self.delegation.collaboration.goal_lifecycle.operator_preview_publisher(
                actor.team_id, actor.session_id, task["source_message_id"])
        except ArtifactError as exc:
            issues.append(_issue("invalid_preview_versions", str(exc)))


    def _verification_receipt(self, actor, task, arguments, receipt_id, dependency_outputs, retired):
        """Read the completed host receipt, scoped to the caller's formal session."""
        match = re.fullmatch(r"([a-f0-9]{32}):(0|[1-9][0-9]{0,8}):(0|[1-9][0-9]{0,8})", receipt_id)
        if match is None:
            return None
        turn_id, step, position = match.groups()
        row = self.db.execute("""SELECT r.name, r.arguments, r.result FROM execution_receipts r
            JOIN turns t ON t.id=r.turn_id WHERE r.turn_id=? AND r.step=? AND r.position=?
            AND t.role=? AND r.state='completed' AND r.name IN ('run_validation', 'verify_package')""",
            (turn_id, int(step), int(position), actor.session_id)).fetchone()
        if row is None:
            return None
        try:
            raw_args = json.loads(row["arguments"])
            declared = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            envelope = json.loads(row["result"])
            result = envelope["result"]
            if envelope["ok"] is not True or not self._passed_assertions(declared, result):
                return None
            manifest = result["inputs"]
            requested = declared["inputs" if row["name"] == "run_validation" else "manifest"]
            if [item["version_id"] for item in manifest] != [item["version_id"] for item in requested]:
                return None
            if row["name"] == "verify_package":
                package = result["package"]
                if result["package_verified"] is not True or package["version_id"] != declared["version_id"]:
                    return None
                manifest = [*manifest, package]
            proof = self._receipt_versions(actor, task, arguments, receipt_id, manifest, declared["assertion_ids"],
                                           dependency_outputs, retired)
            if not proof:
                return None
            digest = self.delegation.collaboration._digest
            return {**proof, "receipt_sha256": digest(receipt_id), "command_sha256": result["command_sha256"],
                    "manifest_sha256": digest(manifest), "browser": bool(result.get("browser")),
                    "environment_sha256": digest([result.get("image_id") or result["sandbox_image"],
                                                  result["timeout_seconds"], bool(result.get("browser"))])}
        except (ArtifactError, KeyError, TypeError, ValueError, AttributeError):
            return None

    @staticmethod
    def _passed_assertions(declared, result):
        ids = declared["assertion_ids"]
        report = result["assertions"]
        assertions = report["assertions"]
        return (
            declared.get("mode", "test") == result["mode"] == "test"
            and result["command_sha256"] == hashlib.sha256(declared["command"].encode("utf-8")).hexdigest()
            and declared.get("expected_exit_codes", [0]) == result["expected_exit_codes"] == [0]
            and result["passed"] is True and result["status"] == "passed"
            and result["execution_status"] == "exited" and result["process_started"] is True
            and type(result["exit_code"]) is int and result["exit_code"] == 0 and result["timed_out"] is False
            and result["inputs_verified"] is True and result["inputs_unchanged"] is True
            and not any(result.get(key) for key in ("cleanup_error", "stdout_truncated", "stderr_truncated"))
            and bool(ids) and len(set(ids)) == len(ids) and report["expected_ids"] == ids
            and report["status"] == "passed" and report["total"] == report["passed"] == len(ids)
            and report["failed"] == 0 and len(assertions) == len(ids)
            and {item["id"] for item in assertions} == set(ids)
            and all(item["passed"] is True for item in assertions)
        )

    def _receipt_versions(self, actor, task, arguments, receipt_id, manifest, assertion_ids,
                          dependency_outputs, retired):
        output_ids = set(arguments["version_ids"])
        cited_ids = {vid for ids in arguments["evidence_versions"].values() for vid in ids}
        dependency_ids = {vid for ids in dependency_outputs.values() for vid in ids}
        cited_dependency_ids = {vid for source, ids in arguments["evidence_versions"].items()
                                for vid in ids if vid in dependency_outputs.get(source, [])}
        pinned_ids = set(task["terms"]["input_version_ids"])
        # Fixed inputs from earlier revisions are no longer auxiliary inputs when
        # they were removed, even if a replacement has a different artifact ID.
        historical = self.db.execute(
            "SELECT data FROM delegation_revisions WHERE task_id=? AND revision<?",
            (task["id"], task["revision"]))
        retired = set(retired)
        for row in historical:
            retired.update(json.loads(row["data"])["terms"]["input_version_ids"])
        editions = {}
        for version_id in output_ids | cited_ids | dependency_ids | pinned_ids:
            metadata = self.artifacts.reference(actor.team_id, version_id)
            if actor.session_id not in {metadata["author_session_id"], *metadata["reader_session_ids"]}:
                return None
            editions.setdefault(metadata["artifact_id"], set()).add(version_id)
        verified = set()
        for item in manifest:
            version_id = item["version_id"]
            # The receipt may also cover a script that is not a deliverable. A missing,
            # revoked or corrupted auxiliary input invalidates the entire check.
            metadata, _ = self.artifacts.resolve(actor.team_id, actor.session_id, version_id)
            if metadata["sha256"] != item["sha256"] or metadata["size"] != item["size"]:
                return None
            if version_id in retired and version_id not in (dependency_ids | pinned_ids):
                return None
            if metadata["artifact_id"] in editions and version_id not in editions[metadata["artifact_id"]]:
                return None
            verified.add(version_id)
        if not (output_ids | cited_dependency_ids).intersection(verified):
            return None
        # Only expose versions already present in the formal result/evidence.
        # Other checked inputs need not be readable by the designated reviewer.
        return {"receipt_id": receipt_id, "version_ids": sorted(verified.intersection(output_ids | cited_ids)),
                "assertion_ids": assertion_ids}

    def candidate_test_receipts(self, actor, task, reviewer, *, turn_id=None, completed=None, publications=()):
        """Offer recent, passing tests of exact approved dependencies to the draft owner."""
        handoff = self.results.dependency_handoff(task, actor)
        visible = self._evidence_candidates(task, reviewer, handoff)
        if not visible and not publications:
            return []
        dependencies, retired = self.results.validation_dependency_scope(task, actor)
        outputs = [entry["version_id"] for entry in publications]
        arguments = {"version_ids": outputs, "evidence_versions": visible}
        rows = self.db.execute(f"""SELECT r.turn_id, r.step, r.position FROM execution_receipts r
            JOIN turns t ON t.id=r.turn_id WHERE t.role=:actor AND r.state='completed'
            AND (:turn IS NULL OR (r.turn_id IN ({WORK_TURNS}) AND (r.turn_id!=:turn OR r.step<=:completed)))
            AND r.name IN ('run_validation','verify_package')
            AND json_extract(r.result, '$.result.passed')=1 AND json_extract(r.result,'$.result.mode')='test'
            ORDER BY r.rowid DESC LIMIT 32""", {"actor": actor.session_id, "turn": turn_id, "completed": completed})
        checks = []
        for turn, step, position in rows:
            proof_id = f"{turn}:{step}:{position}"
            proof = self._verification_receipt(actor, task, arguments, proof_id, dependencies, retired)
            if not proof:
                continue
            covered = set(proof["version_ids"])
            evidence = {source: sorted(covered.intersection(ids)) for source, ids in visible.items()
                        if covered.intersection(ids)}
            check = {"receipt_id": proof_id, "evidence_versions": evidence}
            if turn_id:
                check.update(assertions_passed=len(proof["assertion_ids"]), browser=proof["browser"])
                if covered.intersection(outputs):
                    check["version_ids"] = sorted(covered.intersection(outputs))
            checks.append(check)
            if len(checks) == 8:
                break
        return checks

    def _verification_receipts(self, actor, task, arguments, issues, *, submission_id=None):
        required = task["terms"].get("verification") == "tests"
        if required and not arguments["verification_receipt_ids"]:
            issues.append(_issue("validation_required",
                "Run validation in test mode and include the passing host receipt. A probe cannot satisfy QA."))
        if not arguments["verification_receipt_ids"]:
            return []
        dependency_outputs, retired = self.results.validation_dependency_scope(task, actor, submission_id=submission_id)
        if required and any(not set(arguments["evidence_versions"].get(source, ())).intersection(
                dependency_outputs.get(source, ())) for source in task["terms"]["dependency_ids"]):
            issues.append(_issue("validation_required",
                "Cite the exact approved versions tested for each dependency in evidence_versions."))
            return []
        verified = []
        for receipt_id in arguments["verification_receipt_ids"]:
            receipt = self._verification_receipt(actor, task, arguments, receipt_id, dependency_outputs, retired)
            if receipt is None:
                issues.append(_issue("verification_receipt_unavailable",
                    "A specified host validation receipt is unavailable, failed or does not match this delivery."))
                return []
            verified.append(receipt)
        cited_dependencies = {vid for source, ids in arguments["evidence_versions"].items()
                              for vid in ids if vid in dependency_outputs.get(source, [])}
        covered = {vid for receipt in verified for vid in receipt["version_ids"]}
        if not cited_dependencies <= covered:
            issues.append(_issue("verification_receipt_unavailable",
                "Host validation receipts must cover every explicitly cited dependency version."))
            return []
        if len(arguments["evidence"]) + len(verified) > 32:
            issues.append(_issue("evidence_limit_exceeded", "At most 32 evidence entries, including host receipts, may be submitted."))
        return verified

    def _formal_evidence(self, arguments, verified):
        evidence = list(arguments["evidence"])
        for record in verified:
            receipt = self._public_receipt(record)
            note = "Host validation receipt (declared assertions passed): " + json.dumps(receipt, ensure_ascii=False, sort_keys=True)
            if len(note) > 12000:
                concise = {key: value for key, value in receipt.items() if key != "assertion_ids"}
                concise["assertion_count"] = len(receipt["assertion_ids"])
                concise["assertion_ids_sha256"] = self.delegation.collaboration._digest(receipt["assertion_ids"])
                note = "Host validation receipt (declared assertions passed): " + json.dumps(concise, ensure_ascii=False, sort_keys=True)
            evidence.append(note)
        return evidence

    @staticmethod
    def _public_receipt(receipt):
        return {key: value for key, value in receipt.items() if key != "receipt_id"}

    def submit(self, actor, args, *, on_receipt=None):
        arguments, request_id = self._delivery_arguments(args)
        if not args.evidence:
            raise CollaborationInvalid("Provide observed evidence for the result")
        # TaskResults.command owns the authoritative receipt check and transaction.
        # Skip current preflight only when a receipt may already exist, so a successful
        # call remains replayable after its pending submission has been reviewed.
        existing = self.db.execute("""SELECT receipt FROM collaboration_requests
            WHERE team_id=? AND actor_id=? AND operation='submit_result' AND request_id=?""",
            (actor.team_id, actor.id, request_id)).fetchone()
        if existing is None:
            prepared = self.prepare(actor, args)
            if not prepared["ready"]:
                issues = prepared["issues"]
                code, message = issues[0]["code"], issues[0]["message"]
                if code in {"result_version_unavailable", "evidence_source_unavailable"}:
                    raise TeamNotFound(message)
                if code == "reviewer_access_required":
                    raise CollaborationForbidden(message)
                if code in {"invalid_result_versions", "invalid_preview_versions",
                            "verification_receipt_unavailable", "evidence_limit_exceeded"}:
                    raise CollaborationInvalid(message)
                raise DelegationConflict(message, {"issues": issues})
            verified = prepared["verified_receipts"]
        elif arguments["verification_receipt_ids"]:
            issues = []
            task = self.delegation._visible_task(actor.team_id, actor, args.task_id, args.expected_revision)
            submission_id = json.loads(existing["receipt"])["submission_id"]
            verified = self._verification_receipts(actor, task, arguments, issues, submission_id=submission_id)
            if issues:
                raise CollaborationInvalid(issues[0]["message"])
        else:
            verified = []

        def verify_validation(task):
            issues = []
            current = self._verification_receipts(actor, task, arguments, issues)
            if issues:
                raise CollaborationInvalid(issues[0]["message"])
            return [self._public_receipt(record) for record in current]

        body = SubmitResultInput.model_validate({
            "request_id": request_id, **{key: value for key, value in arguments.items()
                                         if key not in {"task_id", "verification_receipt_ids", "evidence"}},
            "evidence": self._formal_evidence(arguments, verified),
        })
        return self.results.command(actor.team_id, actor, args.task_id, body,
                                    validation_facts=[self._public_receipt(record) for record in verified],
                                    verify_validation=verify_validation if verified else None, on_receipt=on_receipt)
