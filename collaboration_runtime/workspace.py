"""Workspace authorization and tool handlers shared by turns and artifact views."""

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator, model_validator

from .artifacts import ArtifactError, ArtifactNotFound, ArtifactStore
from .sandbox import SandboxError, container_call
from .validation_runner import MAX_EXPANDED, MAX_EXPORTS, distinct_paths, validate_exports
from .validation_tools import ASSERTION_FORMAT
from .validation_feedback import validation_feedback
from .search import SearchError
from .source_fetch import SourceHTTPError, SourceReadError, cache_fallback_url_allowed, fetch_public_source


class WorkspaceNotFound(Exception):
    """The execution identity or resource is not accessible."""


class WorkspaceConflict(Exception):
    """An execution identity is already registered with a different scope."""


@dataclass(frozen=True)
class Actor:
    team_id: str
    session_id: str
    workspace_id: str
    prompt: str
    parent_session_id: str | None = None
    scope_id: str | None = None
    versions: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()


ASSISTANT_DRAFT_TOOLS = frozenset({"create_proposal", "counter_proposal"})
ASSISTANT_FORK_TOOLS = frozenset({"send_fork_message"})
ASSISTANT_EXPERIENCE_TOOLS = frozenset({"retrieve_lessons", "read_lesson", "read_handoff"})


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Identifier = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12_000)]


class PathArgs(ToolArgs):
    path: Text


class WriteArgs(PathArgs):
    content: str


class PatchArgs(PathArgs):
    operation: Literal["replace", "append"] = "replace"
    old_text: str | None = Field(default=None, max_length=12_000)
    new_text: str = Field(max_length=12_000)
    expected_sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")] | None = None

    @model_validator(mode="after")
    def check_operation(self):
        if self.operation == "replace" and not self.old_text:
            raise ValueError("replace requires a nonempty exact old_text")
        if self.operation == "append" and (self.old_text is not None or not self.expected_sha256 or not self.new_text):
            raise ValueError("append requires expected_sha256 and nonempty new_text; omit old_text")
        return self


class CommandArgs(ToolArgs):
    command: Text
    artifact_version_ids: list[Identifier] = Field(default_factory=list, max_length=16)
    measure_timings: bool = False


AssertionId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
ExitCode = Annotated[int, Field(ge=0, le=255)]


class ValidationInput(ToolArgs):
    version_id: Identifier
    path: Annotated[str, StringConstraints(min_length=1, max_length=512)] | None = Field(
        default=None, description="Destination relative path; defaults to the published source_path.")
    executable: bool = Field(default=False, description="Materialize with execute permission, or require owner execute permission in a ZIP.")


class ValidationCommandArgs(ToolArgs):
    browser: bool = Field(default=False, strict=True)
    command: Text | None = None
    mode: Literal["test", "probe"] = "test"
    assertion_ids: list[AssertionId] = Field(default_factory=list, max_length=256)
    expected_exit_codes: list[ExitCode] = Field(default_factory=lambda: [0], min_length=1, max_length=16)

    @model_validator(mode="after")
    def check_expectations(self):
        if len(set(self.expected_exit_codes)) != len(self.expected_exit_codes):
            raise ValueError("expected_exit_codes must be distinct")
        if len(set(self.assertion_ids)) != len(self.assertion_ids):
            raise ValueError("assertion_ids must be distinct")
        if self.command is None:
            if self.browser or self.assertion_ids or self.expected_exit_codes != [0]:
                raise ValueError("command is required when declaring execution expectations")
        elif "\x00" in self.command:
            raise ValueError("command must not contain NUL")
        elif self.mode == "test" and (not self.assertion_ids or self.expected_exit_codes != [0]):
            raise ValueError("test mode requires nonempty assertion_ids and expected_exit_codes=[0]")
        elif self.mode == "probe" and self.assertion_ids:
            raise ValueError("probe mode declares expected exit codes; omit assertion_ids")
        return self


class RunValidationArgs(ValidationCommandArgs):
    command: Text
    inputs: list[ValidationInput] = Field(max_length=16)
    exports: list[str] = Field(default_factory=list, max_length=MAX_EXPORTS,
        description="Relative PNG paths under /scratch to save at the same private workspace paths. "
                    "Up to 8, 1 MiB each, 4 MiB total. No overwrites.")

    _validate_exports = field_validator("exports")(validate_exports)


class VerifyPackageArgs(ValidationCommandArgs):
    version_id: Identifier
    manifest: list[ValidationInput] = Field(min_length=1, max_length=128)


class PublishArgs(PathArgs):
    reader_session_ids: list[Identifier] = Field(max_length=32)
    artifact_id: Identifier | None = None
    force_new_version: bool = Field(default=False, strict=True, description="Create a new version even when content and readers are unchanged.")
    share_with_operator: bool = Field(default=False, strict=True,
        description="Let the requester download this exact version as an unreviewed preview for the current goal.")


class TextWindowArgs(ToolArgs):
    start_char: int = Field(default=0, ge=0)
    max_chars: int | None = Field(default=None, ge=1, le=40_000)


class ReadArtifactArgs(TextWindowArgs):
    version_id: Identifier


class SearchArgs(ToolArgs):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
    limit: int = Field(default=5, ge=1, le=10)


class SearchResultArgs(ToolArgs):
    search_id: Identifier


class SourceArgs(TextWindowArgs):
    search_id: Identifier | None = None
    url: Text | None = None
    result_id: int | None = Field(default=None, ge=1, strict=True)


class SourceRecordArgs(TextWindowArgs):
    source_id: Identifier


TOOLS = {
    "read_file": (PathArgs, "Read a UTF-8 file and its current sha256 from your private workspace using a workspace-relative POSIX path "
                   "without the /workspace/ prefix. For authorized /inputs versions use read_artifact instead."),
    "create_file": (WriteArgs, "Create a new UTF-8 file in your private workspace. It fails if the path exists. "
                    "Use an existing draft when restarting or revising; use read_file and update_file to continue it."),
    "update_file": (WriteArgs, "Replace an existing UTF-8 file in your private workspace."),
    "apply_patch": (PatchArgs, "Atomically edit part of an existing UTF-8 workspace file. Replace one exact unique "
                    "old_text with new_text, optionally pinning the current expected_sha256 from read_file. "
                    "For operation=append, pin expected_sha256 and supply only the new_text. Fragments retain whitespace "
                    "and are limited to 12,000 characters. On conflict read the latest file before retrying."),
    "delete_file": (PathArgs, "Delete a regular file in your private workspace."),
    "run_command": (CommandArgs, "Run a command or tests in your workspace. Pass exact artifact version IDs to import them read-only. "
                    "Every call starts a fresh /bin/sh container with no external network and a 20-second limit. "
                    "Use workspace-relative paths, /inputs/<version_id>/artifact for versions explicitly listed in artifact_version_ids, "
                    "and the private workspace to retain files across calls. /tmp is fresh and noexec. "
                    "Use POSIX shell syntax or Python; use Python urllib.request for local HTTP tests. "
                    "Use Python zipfile to inspect or extract ZIP archives. "
                    "Use run_validation for version-pinned integration checks and verify_package for clean ZIP verification. "
                    "Set measure_timings only when diagnosing sandbox latency."),
    "run_validation": (RunValidationArgs, "Run a declared check in a clean disposable workspace with no network. "
                       "Supply exact authorized inputs as {version_id,path?,executable?}; each is verified and materialized "
                       "at its relative path, defaulting to source_path. No private role files carry over. "
                       "The relative input tree is read-only throughout execution; use /scratch for temporary files and writable copies. "
                       "Set browser=true only for a UI check when the host offers a browser image. "
                       "For screenshots write /scratch/qa/page.png and set exports=['qa/page.png']. Check exports_complete "
                       "separately from passed, then publish_artifact from the saved path. Do not print image bytes. "
                       "The total container deadline is 70 seconds and /tmp remains noexec. For a probe, set mode=probe "
                       "and declare expected_exit_codes. For a test declare assertion_ids and use the following report. " + ASSERTION_FORMAT),
    "verify_package": (VerifyPackageArgs, "Verify an authorized ZIP version against a complete manifest of authorized file versions "
                        "as {version_id,path?,executable?}. List every expected file and set executable=true for executable scripts. "
                        "Checks safe paths, file sizes, exact SHA-256 content and executable permissions before extracting into a "
                        "fresh read-only workspace. Use /scratch for temporary files and writable copies. Optionally provide an acceptance command with test assertion_ids, or mode=probe "
                        "with expected_exit_codes. The optional browser profile follows run_validation. The same 70-second isolated limit applies. " + ASSERTION_FORMAT),
    "list_workspace_readers": (ToolArgs, "List eligible participants for your artifact publication."),
    "publish_artifact": (PublishArgs, "Publish by workspace path to eligible reader session or member IDs. For a first edition omit artifact_id; "
                         "for a revision reuse the artifact_id from your publication receipt. An unchanged operator preview may reuse its existing version unless force_new_version=true. "
                         "Set share_with_operator=true to preview a useful draft for the requester."),
    "list_artifacts": (ToolArgs, "List artifact versions you are authorized to read."),
    "read_artifact": (ReadArtifactArgs, "Read an authorized UTF-8 version and get its read-only mount path. "
                      "Use max_chars and start_char for an excerpt."),
    "search_web": (SearchArgs, "Search the web and save URLs and excerpts. Check the provider and any fallback reason."),
    "get_search_result": (SearchResultArgs, "Retrieve a search record made by this execution session."),
    "read_source": (SourceArgs, "Record evidence from your own search result using its full search_id and either result_id (1-based) or exact URL. An exact URL alone can match your latest search containing it. "
                    "Supports accessible HTML, text and text-based PDFs. If a site rejects access, use a different "
                    "public result. Search excerpts are leads. Responses contain at most 40,000 characters; use get_source with start_char to continue."),
    "get_source": (SourceRecordArgs, "Retrieve your recorded source text and provenance. Responses contain at most 40,000 characters; use start_char and max_chars to page through retained text. To share citation evidence, publish the relevant text and provenance as an authorized artifact."),
}


def _text_window(record, field, args):
    if args.start_char == 0 and args.max_chars is None:
        return record
    value = record[field]
    start = min(args.start_char, len(value))
    end = len(value) if args.max_chars is None else min(start + args.max_chars, len(value))
    return {**record, field: value[start:end], "text_range": {
        "start_char": start, "end_char": end, "total_chars": len(value),
    }}


def _source_window(record, args):
    value = record['text']
    if args.start_char >= len(value) and args.start_char > 0:
        action = ('The stored source is incomplete. Try an accessible alternative source or mark the evidence gap.'
                  if record.get('truncated') else 'Choose a start_char smaller than the stored text length.')
        raise SourceReadError('source_range_unavailable', 'No retained source text at this offset', action)
    end = min(args.start_char + (args.max_chars or 40_000), len(value))
    result = dict(record)
    if args.start_char or args.max_chars is not None or end < len(value):
        result['text'] = value[args.start_char:end]
        result['text_range'] = {'start_char': args.start_char, 'end_char': end, 'total_chars': len(value)}
    if end < len(value):
        result['next_action'] = f"Call get_source with source_id {record['source_id']} and start_char {end} to continue."
        if record.get('truncated'):
            result['next_action'] += ' The stored source is incomplete; after reading it, use an accessible alternative source or mark the evidence gap.'
    elif record.get('truncated'):
        result['next_action'] = ('The stored source is incomplete because an extraction limit was reached. '
                                 'Try an accessible alternative source or mark the evidence gap.')
    return result


class WorkspaceService:
    def __init__(self, db, teams, sandbox, root: Path, search=None):
        self.db = db
        self.teams = teams
        self.sandbox = sandbox
        self.artifacts = ArtifactStore(db, root)
        self.search = search
        self.goal_lifecycle = None
        self.assistant_access = None
        self.assistant_readers = None
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS assistant_workspaces (
                session_id TEXT PRIMARY KEY,
                details TEXT NOT NULL,
                enabled INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workspace_searches (
                search_id TEXT PRIMARY KEY,
                team_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                scope_id TEXT,
                query TEXT NOT NULL,
                results TEXT NOT NULL,
                upstream_status TEXT NOT NULL DEFAULT 'ok',
                provider TEXT,
                fallback_reason TEXT
            );
            CREATE TABLE IF NOT EXISTS workspace_sources (
                source_id TEXT PRIMARY KEY, team_id TEXT NOT NULL, session_id TEXT NOT NULL,
                scope_id TEXT, data TEXT NOT NULL
            );
        """)
        columns = {row['name'] for row in self.db.execute('PRAGMA table_info(workspace_searches)')}
        if 'upstream_status' not in columns:
            self.db.execute("ALTER TABLE workspace_searches ADD COLUMN upstream_status TEXT NOT NULL DEFAULT 'ok'")
        if 'provider' not in columns:
            self.db.execute("ALTER TABLE workspace_searches ADD COLUMN provider TEXT")
        if 'fallback_reason' not in columns:
            self.db.execute("ALTER TABLE workspace_searches ADD COLUMN fallback_reason TEXT")

    def _member_actor(self, session_id: str) -> Actor | None:
        member = self.teams.session(session_id)
        if member is None:
            return None
        return Actor(member["team_id"], session_id, member["workspace_id"], member["prompt"])

    def actor(self, session_id: str) -> Actor:
        member = self._member_actor(session_id)
        if member is not None:
            return member
        row = self.db.execute(
            "SELECT details FROM assistant_workspaces WHERE session_id = ? AND enabled = 1",
            (session_id,),
        ).fetchone()
        if row is None:
            raise WorkspaceNotFound("Execution session not found")
        details = json.loads(row["details"])
        parent = self._member_actor(details["parent_session_id"])
        if parent is None or parent.team_id != details["team_id"]:
            raise WorkspaceNotFound("Execution session not found")
        if self.assistant_access is not None:
            self.assistant_access(session_id)
        return Actor(**details)

    def assistant_details(
        self, *, parent_session_id: str, session_id: str, scope_id: str, prompt: str,
        version_ids: list[str], allowed_tools: list[str],
    ) -> dict:
        parent = self._member_actor(parent_session_id)
        if parent is None or self._member_actor(session_id) is not None:
            raise WorkspaceNotFound("Parent or assistant identity is unavailable")
        if UUID(session_id).hex != session_id or not scope_id.strip() or not prompt.strip():
            raise ValueError("A stable assistant ID, scope and prompt are required")
        if not set(allowed_tools) <= (
            TOOLS.keys() | ASSISTANT_DRAFT_TOOLS | ASSISTANT_FORK_TOOLS | ASSISTANT_EXPERIENCE_TOOLS
        ):
            raise ValueError("Assistant tools must be registered workspace tools")
        for version_id in version_ids:
            self.artifacts.resolve(parent.team_id, parent.session_id, version_id)
        return {
            "team_id": parent.team_id, "session_id": session_id,
            "workspace_id": f"ws-{uuid5(UUID(session_id), 'assistant-workspace').hex}",
            "prompt": prompt, "parent_session_id": parent_session_id, "scope_id": scope_id,
            "versions": sorted(set(version_ids)), "allowed_tools": sorted(set(allowed_tools)),
        }

    def install_assistant(self, details):
        session_id = details["session_id"]
        serialized = json.dumps(details, ensure_ascii=False, sort_keys=True)
        self.db.execute("INSERT OR IGNORE INTO assistant_workspaces VALUES (?, ?, 1)", (session_id, serialized))
        existing = self.db.execute(
            "SELECT details, enabled FROM assistant_workspaces WHERE session_id = ?", (session_id,),
        ).fetchone()
        if existing["details"] != serialized or not existing["enabled"]:
            raise WorkspaceConflict("Assistant identity already has a different or revoked scope")

    async def register_assistant(
        self, *, parent_session_id: str, session_id: str, scope_id: str, prompt: str,
        version_ids: list[str], allowed_tools: list[str],
    ) -> Actor:
        """Prepare a helper workspace before recording its scope."""
        details = self.assistant_details(parent_session_id=parent_session_id, session_id=session_id,
                                         scope_id=scope_id, prompt=prompt, version_ids=version_ids,
                                         allowed_tools=allowed_tools)
        await self._container_call(self.actor(parent_session_id), "prepare", self.sandbox.prepare, details["workspace_id"])
        with self.db:
            self.install_assistant(details)
        return self.actor(session_id)

    def revoke_assistant(self, session_id: str):
        with self.db:
            self.db.execute("UPDATE assistant_workspaces SET enabled = 0 WHERE session_id = ?", (session_id,))

    @staticmethod
    def _has_tool(actor: Actor, name: str) -> bool:
        return actor.parent_session_id is None or name in actor.allowed_tools

    def tools_for(self, session_id: str) -> list[dict]:
        actor = self.actor(session_id)
        return [
            {"type": "function", "function": {
                "name": name, "description": description, "parameters": args.model_json_schema(),
            }}
            for name, (args, description) in TOOLS.items() if self._has_tool(actor, name)
        ]

    @staticmethod
    def _artifact_view(metadata: dict) -> dict:
        return {**metadata, "path": f"/inputs/{metadata['version_id']}/artifact"}

    def _resolve(self, actor: Actor, version_id: str) -> tuple[dict, Path]:
        if actor.parent_session_id is None:
            return self.artifacts.resolve(actor.team_id, actor.session_id, version_id)
        if version_id in actor.versions:
            return self.artifacts.resolve(actor.team_id, actor.parent_session_id, version_id)
        if any(item["version_id"] == version_id for item in self._own_versions(actor)):
            return self.artifacts.resolve(actor.team_id, actor.session_id, version_id)
        raise ArtifactNotFound("Artifact version not found")

    def _validation_inputs(self, actor: Actor, requested: list[ValidationInput]) -> tuple[list[dict], dict[str, Path]]:
        manifest = []
        mounts = {}
        for item in requested:
            metadata, source = self._resolve(actor, item.version_id)
            manifest.append({"version_id": item.version_id, "path": item.path or metadata["source_path"],
                             "sha256": metadata["sha256"], "size": metadata["size"], "executable": item.executable})
            mounts[item.version_id] = source
        try:
            distinct_paths((item["path"], False) for item in manifest)
        except ValueError as exc:
            raise SandboxError(str(exc)) from None
        if sum(item["size"] for item in manifest) > MAX_EXPANDED:
            raise SandboxError("validation input set exceeds 16 MiB")
        return manifest, mounts

    def _own_versions(self, actor: Actor) -> list[dict]:
        return [
            item for item in self.artifacts.list_for(actor.team_id, actor.session_id)
            if item["author_session_id"] == actor.session_id
        ]

    def resolve_number(self, session_id: str, artifact_id: str, version: int) -> tuple[dict, Path]:
        actor = self.actor(session_id)
        if not self._has_tool(actor, "read_artifact"):
            raise ArtifactNotFound("Artifact version not found")
        if actor.parent_session_id is None:
            return self.artifacts.resolve_number(actor.team_id, session_id, artifact_id, version)
        inherited = [
            item for item in self.artifacts.list_for(actor.team_id, actor.parent_session_id)
            if item["version_id"] in actor.versions
        ]
        for item in [*self._own_versions(actor), *inherited]:
            if item["artifact_id"] == artifact_id and item["version"] == version:
                return self._resolve(actor, item["version_id"])
        raise ArtifactNotFound("Artifact version not found")

    def _readers(self, actor: Actor) -> list[dict]:
        allowed = {actor.parent_session_id}
        if actor.parent_session_id is not None and self.assistant_readers is not None:
            allowed.update(self.assistant_readers(actor.session_id))
        return [
            {key: member[key] for key in ("session_id", "member_id", "role_id", "name")}
            for member in self.teams.get(actor.team_id)["members"]
            if member["session_id"] != actor.session_id
            and (actor.parent_session_id is None or member["session_id"] in allowed)
        ]

    def publication_readers(self, actor: Actor, requested: list[str]) -> list[str]:
        member = self.teams.session(actor.session_id)
        own_ids = {actor.session_id}
        if member is not None:
            own_ids.add(member["member_id"])
        eligible = self._readers(actor)
        aliases = {r["member_id"]: r["session_id"] for r in eligible}
        sessions = {r["session_id"] for r in eligible}
        readers = []
        for reader in requested:
            if reader in own_ids:
                continue
            session = aliases.get(reader, reader)
            if session not in sessions or (reader in sessions and session != reader):
                raise WorkspaceNotFound("Artifact reader unavailable. Choose session IDs from list_workspace_readers.")
            if session not in readers:
                readers.append(session)
        return readers

    async def execute(self, session_id: str, name: str, raw_arguments: str, *, work_message_id=None,
                      prior_version=None) -> dict:
        try:
            actor = self.actor(session_id)
            if name not in TOOLS or not self._has_tool(actor, name):
                return {"ok": False, "error": "Tool not available for this execution session"}
            args = TOOLS[name][0].model_validate_json(raw_arguments)
            result = await self._execute(actor, name, args, work_message_id=work_message_id, prior_version=prior_version)
            self.actor(session_id)
            return {"ok": True, "result": result}
        except ValidationError as exc:
            if name == "read_source":
                error = "Invalid read_source arguments: copy the full 32-character search_id from your own search, and provide a positive integer result_id or exact URL; an exact URL can also be used alone"
            else:
                error = "Invalid tool arguments"
            result = {"ok": False, "error": error, "errors": validation_feedback(exc, TOOLS[name][0])}
            if name == "run_validation" and any(item["path"][:1] == ["exports"] for item in result["errors"]):
                result["next_action"] = ("Use up to 8 distinct relative PNG paths in exports. For /scratch/qa/page.png "
                                         "declare qa/page.png, without the /scratch/ prefix.")
            return result
        except UnicodeError:
            result = {"ok": False, "error": "This tool requires UTF-8 text"}
            if name == "read_artifact":
                result["next_action"] = ("For binary files, pass artifact_version_ids to run_command and inspect "
                                         "/inputs/<version_id>/artifact without printing the binary data.")
            elif name == "read_file":
                result["next_action"] = "Use run_command to inspect private binary files or publish_artifact to share them."
            return result
        except ArtifactNotFound as exc:
            if name == "publish_artifact":
                return {"ok": False, "error": str(exc),
                        "next_action": "For a first edition, omit artifact_id. For a revision, copy artifact_id "
                                       "from your previous publication receipt or your own entry in list_artifacts."}
            if name in {"read_artifact", "run_command", "run_validation", "verify_package"}:
                hint = ("Ask your parent to hand off the exact version." if actor.parent_session_id else
                        "Use get_current_work on your own task or check_task_handoff for approved input versions. "
                        "If publisher_action_required, notify the dispatcher or publisher to arrange sharing.")
                return {"ok": False, "error": "Artifact version not found. Check the ID with list_artifacts "
                                              "or confirm the version with the publisher.", "next_action": hint}
            return {"ok": False, "error": str(exc)}
        except SourceHTTPError as exc:
            result = {"ok": False, "error": str(exc), "status": exc.status_code, "code": "source_http_status"}
            if exc.status_code in {202, 401, 403, 404, 406, 410, 429}:
                result["next_action"] = (
                    "Try a different accessible public source with read_source. Use a search excerpt as a lead "
                    "and mark any claim you cannot verify."
                )
            return result
        except SourceReadError as exc:
            return {"ok": False, "error": str(exc), "code": exc.code, "next_action": exc.next_action}
        except (WorkspaceNotFound, ArtifactError, SearchError, SandboxError) as exc:
            result = {"ok": False, "error": str(exc)}
            if name == "read_file" and isinstance(exc, SandboxError) and args.path.startswith("/inputs/"):
                result["next_action"] = ("Use read_artifact with the authorized version_id for text. For commands, "
                                         "pass artifact_version_ids on every call to mount /inputs/<version_id>/artifact.")
            if name == "create_file" and isinstance(exc, SandboxError) and str(exc) == "workspace file already exists":
                result["next_action"] = ("Reuse the existing draft. Call read_file if needed and use update_file "
                                         "for a replacement only if changes are required. Keep published versions pinned.")
            if name == "apply_patch" and isinstance(exc, SandboxError):
                result["next_action"] = "Read the current file with read_file and use its exact text and sha256 before retrying."
            return result

    def _recover_publication(self, actor, args, version_id, readers, data, can_reuse):
        """Verify the current file, audience and latest intact edition before reuse."""
        row = self.db.execute("""
            SELECT 1 FROM artifact_versions v WHERE v.version_id=? AND v.team_id=? AND v.author_session_id=?
            AND NOT EXISTS (SELECT 1 FROM artifact_versions newer
                            WHERE newer.artifact_id=v.artifact_id AND newer.version>v.version)
        """, (version_id, actor.team_id, actor.session_id)).fetchone()
        if not row:
            return None
        version = self._resolve(actor, version_id)[0]
        if (version["scope_id"] != actor.scope_id or version["source_path"] != args.path
                or set(readers) != set(version["reader_session_ids"])
                or hashlib.sha256(data).hexdigest() != version["sha256"]
                or (args.artifact_id and args.artifact_id != version["artifact_id"])
                or (can_reuse and not can_reuse(version_id))):
            return None
        result = {**self._artifact_view(version), "reused": True}
        if args.share_with_operator:
            result["shared_with_operator"] = True
        return result

    async def _container_call(self, actor, name, function, *args, **kwargs):
        """Keep authorization checks on the event loop and wait for hard cleanup."""
        def check_scope():
            current = self.actor(actor.session_id)
            if current != actor or not self._has_tool(current, name):
                raise WorkspaceNotFound("Execution session scope changed")

        return await container_call(function, *args, check_scope=check_scope, **kwargs)

    async def _execute(self, actor: Actor, name: str, args, *, work_message_id=None, prior_version=None):
        workspace = actor.workspace_id
        if name == "read_file":
            if args.path.startswith("/inputs/"):
                raise SandboxError("read_file only reads private workspace paths")
            if args.path.startswith("/workspace/"):
                raise SandboxError("Use a workspace-relative path without the /workspace/ prefix for read_file.")
            content = await self._container_call(actor, name, self.sandbox.read_bytes, workspace, args.path)
            return {"path": args.path, "content": content.decode("utf-8"), "sha256": hashlib.sha256(content).hexdigest()}
        if name in {"create_file", "update_file"}:
            mode = "create" if name == "create_file" else "update"
            changed = await self._container_call(actor, name, self.sandbox.write_bytes, workspace, args.path,
                                                 args.content.encode("utf-8"), mode=mode)
            if mode == "update" and type(changed) is bool:
                return {"path": args.path, "changed": changed}
            return {"path": args.path}
        if name == "apply_patch":
            return await self._container_call(actor, name, self.sandbox.apply_patch, workspace, args.path,
                                           operation=args.operation, old_text=args.old_text,
                                           new_text=args.new_text, expected_sha256=args.expected_sha256)
        if name == "delete_file":
            await self._container_call(actor, name, self.sandbox.delete_file, workspace, args.path)
            return {"path": args.path}
        if name == "run_command":
            inputs = {version_id: self._resolve(actor, version_id)[1] for version_id in args.artifact_version_ids}
            timing = {"measure_timings": True} if args.measure_timings else {}
            return await self._container_call(actor, name, self.sandbox.run, workspace, args.command, inputs=inputs, **timing)
        if name in {"run_validation", "verify_package"}:
            package = None
            options = {}
            if name == "run_validation":
                if args.exports:
                    if not all(self._has_tool(actor, tool) for tool in ("create_file", "read_file")):
                        raise WorkspaceNotFound("Validation exports require create_file and read_file in this session")
                    options["exports"] = args.exports
                manifest, mounts = self._validation_inputs(actor, args.inputs)
            else:
                metadata, source = self._resolve(actor, args.version_id)
                package = {key: metadata[key] for key in ("version_id", "sha256", "size", "source_path")}
                manifest, _ = self._validation_inputs(actor, args.manifest)
                mounts = {args.version_id: source}
            return await self._container_call(actor, name, self.sandbox.run_validation, workspace, inputs=mounts, manifest=manifest,
                                           package=package, command=args.command, mode=args.mode, browser=args.browser,
                                           assertion_ids=args.assertion_ids, expected_exit_codes=args.expected_exit_codes, **options)
        if name == "list_workspace_readers":
            return self._readers(actor)
        if name == "publish_artifact":
            readers = self.publication_readers(actor, args.reader_session_ids)
            on_published = None
            can_reuse = None
            if args.share_with_operator:
                if self.goal_lifecycle is None:
                    raise WorkspaceNotFound("Sharing a preview requires an active user assignment.")
                on_published, can_reuse = self.goal_lifecycle.operator_preview_publisher(
                    actor.team_id, actor.session_id, work_message_id,
                )
            data = await self._container_call(actor, name, self.sandbox.read_bytes, workspace, args.path)
            self.actor(actor.session_id)
            if prior_version and not args.force_new_version:
                reused = self._recover_publication(actor, args, prior_version, readers, data, can_reuse)
                if reused:
                    return reused
            result = self._artifact_view(self.artifacts.publish(
                team_id=actor.team_id, author_session_id=actor.session_id,
                source_path=args.path, content=data, reader_session_ids=readers,
                artifact_id=args.artifact_id, scope_id=actor.scope_id, on_published=on_published,
                reuse_unchanged=bool(args.artifact_id) and args.share_with_operator and not args.force_new_version,
                can_reuse=can_reuse,
            ))
            if on_published is not None:
                result["shared_with_operator"] = True
            return result
        if name == "list_artifacts":
            versions = (
                self.artifacts.list_for(actor.team_id, actor.session_id)
                if actor.parent_session_id is None else self._own_versions(actor)
            )
            for version_id in actor.versions:
                try:
                    versions.append(self._resolve(actor, version_id)[0])
                except ArtifactNotFound:
                    continue
            return list({item["version_id"]: self._artifact_view(item) for item in versions}.values())
        if name == "read_artifact":
            metadata, path = self._resolve(actor, args.version_id)
            record = {**self._artifact_view(metadata), "content": path.read_text(encoding="utf-8")}
            return _text_window(record, "content", args)
        if name == "search_web":
            return await self._search(actor, args.query, args.limit)
        if name == "get_search_result":
            return self._search_record(actor, args.search_id)
        if name == "read_source":
            if (args.url is None) == (args.result_id is None):
                raise SourceReadError(
                    'source_selector_required', 'Provide exactly one of result_id or url',
                    'Use the result_id returned by get_search_result for this search_id. Omit url when using result_id.',
                )
            if args.search_id is None:
                if args.url is None:
                    raise SourceReadError(
                        'source_selector_required', 'A result_id requires search_id',
                        'Copy the full search_id from your own search_web result, or use an exact URL alone.',
                    )
                search_id = self._search_id_for_url(actor, args.url)
            else:
                search_id = args.search_id
            search = self._search_record(actor, search_id)
            if args.result_id is not None:
                if args.result_id > len(search['results']):
                    raise SourceReadError(
                        'source_result_mismatch', 'result_id out of bounds for this search record',
                        'Use get_search_result with this search_id and copy a result_id from its results.',
                    )
                url = search['results'][args.result_id - 1]['url']
            else:
                url = args.url
                if url not in [item['url'] for item in search['results']]:
                    raise SourceReadError(
                        'source_result_mismatch', 'URL not found in this search record',
                        'Use result_id from get_search_result for this search_id, or search for the intended URL.',
                    )
            try:
                result = await asyncio.to_thread(fetch_public_source, url)
            except SourceReadError as exc:
                if (not exc.fallback_eligible or search['provider'] != 'exa'
                        or not cache_fallback_url_allowed(url) or self.search is None
                        or not hasattr(self.search, 'cached_contents')):
                    raise
                try:
                    result = await self.search.cached_contents(url)
                except SearchError:
                    raise SourceReadError(
                        'source_cache_unavailable', f'{exc}. Exa has no usable cached source text.',
                        'Use a different primary source for this claim, or mark the evidence gap. '
                        'Retrying this result or citing its search excerpt will not verify the claim.',
                    ) from None
            result.setdefault('content_provider', 'direct')
            self.actor(actor.session_id)
            result.update(source_id=uuid4().hex, search_id=search_id,
                          evidence_kind='source_text',
                          retrieved_at=datetime.now(timezone.utc).isoformat())
            window = _source_window(result, args)
            with self.db:
                self.db.execute('INSERT INTO workspace_sources VALUES (?, ?, ?, ?, ?)',
                    (result['source_id'], actor.team_id, actor.session_id, actor.scope_id, json.dumps(result, ensure_ascii=False)))
            return window
        row = self.db.execute('SELECT data FROM workspace_sources WHERE source_id = ? AND team_id = ? AND session_id = ? AND scope_id IS ?',
                              (args.source_id, actor.team_id, actor.session_id, actor.scope_id)).fetchone()
        if row is None:
            raise SourceReadError(
                'source_record_unavailable', 'Source record not found',
                'Use a source_id returned by read_source in your current session. '
                'For a teammate’s evidence, ask for an authorized artifact with the source and relevant passage.',
            )
        source = json.loads(row['data'])
        source.setdefault('evidence_kind', 'source_text')
        return _source_window(source, args)

    async def _search(self, actor: Actor, query: str, limit: int):
        if self.search is None:
            raise SearchError("Search is not configured on the host. Set EXA_API_KEY or COURSE_SEARCH_URL and restart the host.")
        results = await self.search.search(query, limit)
        self.actor(actor.session_id)
        search_id = uuid4().hex
        upstream_status = "degraded" if getattr(results, "degraded", False) else "ok"
        provider = getattr(results, "provider", None)
        fallback_reason = getattr(results, "fallback_reason", None)
        with self.db:
            self.db.execute(
                """INSERT INTO workspace_searches
                   (search_id, team_id, session_id, scope_id, query, results, upstream_status, provider, fallback_reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (search_id, actor.team_id, actor.session_id, actor.scope_id, query,
                 json.dumps(results, ensure_ascii=False), upstream_status, provider, fallback_reason),
            )
        return {"search_id": search_id, "query": query, "results": [{**item, "result_id": i} for i, item in enumerate(results, 1)],
                "upstream_status": upstream_status, "provider": provider, "fallback_reason": fallback_reason,
                "evidence_kind": "search_excerpt"}

    def _search_id_for_url(self, actor: Actor, url: str):
        row = self.db.execute(
            """SELECT s.search_id FROM workspace_searches AS s
               WHERE s.team_id = ? AND s.session_id = ? AND s.scope_id IS ?
                 AND EXISTS (SELECT 1 FROM json_each(s.results) AS item
                             WHERE json_extract(item.value, '$.url') = ?)
               ORDER BY s.rowid DESC LIMIT 1""",
            (actor.team_id, actor.session_id, actor.scope_id, url),
        ).fetchone()
        return row['search_id'] if row is not None else None

    def _search_record(self, actor: Actor, search_id: str | None):
        row = self.db.execute(
            """SELECT query, results, upstream_status, provider, fallback_reason FROM workspace_searches
               WHERE search_id = ? AND team_id = ? AND session_id = ? AND scope_id IS ?""",
            (search_id, actor.team_id, actor.session_id, actor.scope_id),
        ).fetchone()
        if row is None:
            raise SourceReadError(
                "search_record_unavailable", "Search record not found",
                "Use search_web to get a search_id in your current session. "
                "For a teammate’s evidence, ask for an authorized artifact with the source and relevant passage.",
            )
        return {"search_id": search_id, "query": row["query"], "results": [{**item, "result_id": i} for i, item in enumerate(json.loads(row["results"]), 1)],
                "upstream_status": row["upstream_status"], "provider": row["provider"],
                "fallback_reason": row["fallback_reason"], "evidence_kind": "search_excerpt"}
