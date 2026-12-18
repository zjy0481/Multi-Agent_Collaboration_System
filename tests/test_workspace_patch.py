"""Exercise controlled edits through the real workspace and Docker boundary."""
import asyncio
import hashlib
import json
import os
import sqlite3
from uuid import uuid4

import pytest

from collaboration_runtime.sandbox import DockerSandbox
from collaboration_runtime.workspace import WorkspaceService


pytestmark = pytest.mark.skipif(os.environ.get("RUN_DOCKER_TESTS") != "1", reason="requires local sandbox image")


@pytest.fixture
def workspace(tmp_path):
    sandbox = DockerSandbox(tmp_path / "sandbox")
    identity = uuid4().hex
    workspace_id = f"ws-{identity}"

    class Teams:
        def session(self, session_id):
            if session_id == identity:
                return {"team_id": "test-team", "workspace_id": workspace_id, "prompt": "test"}

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    service = WorkspaceService(db, Teams(), sandbox, tmp_path / "artifacts")
    try:
        yield sandbox, workspace_id, service, identity
    finally:
        db.close()
        sandbox.cleanup(workspace_id)


def call(workspace, name, **args):
    _, _, service, identity = workspace
    return asyncio.run(service.execute(identity, name, json.dumps(args)))


def test_full_update_reports_actual_byte_changes(workspace):
    sandbox, role, _, _ = workspace
    sandbox.write_bytes(role, "app.txt", b"same", mode="create")
    for text, changed in [("same", False), ("diff", True), ("different length", True), ("", True), ("", False)]:
        result = call(workspace, "update_file", path="app.txt", content=text)
        assert result == {"ok": True, "result": {"path": "app.txt", "changed": changed}}
    assert sandbox.read_bytes(role, "app.txt") == b""


def test_patch_exact_match_and_guarded_append(workspace):
    sandbox, role, _, _ = workspace
    sandbox.write_bytes(role, "app.txt", b"alpha\nbeta\n", mode="create")
    start = hashlib.sha256(b"alpha\nbeta\n").hexdigest()
    read = call(workspace, "read_file", path="app.txt")
    result = call(workspace, "apply_patch", path="app.txt", old_text="beta", new_text="gamma")
    assert result["ok"], result
    assert read["result"].get("sha256") == start
    after = hashlib.sha256(b"alpha\ngamma\n").hexdigest()
    assert result["result"] == {"path": "app.txt", "previous_sha256": start, "sha256": after, "changed": True}
    append = call(workspace, "apply_patch", path="app.txt", operation="append", new_text="\nend\n", expected_sha256=after)
    assert append["ok"], append
    assert sandbox.read_bytes(role, "app.txt") == b"alpha\ngamma\n\nend\n"
    replay = call(workspace, "apply_patch", path="app.txt", operation="append", new_text="\nend\n", expected_sha256=after)
    assert not replay["ok"] and "hash" in replay["error"].lower()
    no_change = call(workspace, "apply_patch", path="app.txt", old_text="gamma", new_text="gamma")
    assert no_change["ok"] and no_change["result"]["changed"] is False
    assert sandbox.read_bytes(role, "app.txt") == b"alpha\ngamma\n\nend\n"


def test_patch_rejects_ambiguous_stale_and_unsafe_edits(workspace):
    sandbox, role, service, identity = workspace
    assert "apply_patch" in {tool["function"]["name"] for tool in service.tools_for(identity)}
    sandbox.write_bytes(role, "original", b"aaa", mode="create")
    assert sandbox.run(role, "mkdir folder && ln -s original link && ln -s folder linked-dir")['exit_code'] == 0
    for args in (
        {"path": "original", "old_text": "aa", "new_text": "x"},
        {"path": "original", "old_text": "absent", "new_text": "x"},
        {"path": "original", "old_text": "aaa", "new_text": "x", "expected_sha256": "0" * 64},
        {"path": "original", "operation": "append", "new_text": "x"},
        {"path": "original", "old_text": "", "new_text": "x"},
        {"path": "link", "old_text": "aaa", "new_text": "x"},
        {"path": "linked-dir/file", "operation": "append", "new_text": "x", "expected_sha256": "0" * 64},
        {"path": "../original", "old_text": "aaa", "new_text": "x"},
    ):
        result = call(workspace, "apply_patch", **args)
        assert not result["ok"], (args, result)
    assert sandbox.read_bytes(role, "original") == b"aaa"
    assert sandbox.run(role, "test -L link && test -L linked-dir && test -z \"$(find . -name '.collab-write-*')\"")['exit_code'] == 0


def test_patch_same_hash_concurrent_writers_and_mode(workspace):
    sandbox, role, service, identity = workspace
    sandbox.write_bytes(role, "script.sh", b"#!/bin/sh\n", mode="create")
    assert sandbox.run(role, "chmod 755 script.sh")['exit_code'] == 0
    digest = hashlib.sha256(b"#!/bin/sh\n").hexdigest()

    async def apply_both():
        return await asyncio.gather(*[
            service.execute(identity, "apply_patch", json.dumps({"path": "script.sh", "operation": "append",
                            "new_text": text, "expected_sha256": digest}))
            for text in ("echo first\n", "echo second\n")
        ])

    results = asyncio.run(apply_both())
    assert sum(result["ok"] for result in results) == 1, results
    assert sandbox.read_bytes(role, "script.sh") in (b"#!/bin/sh\necho first\n", b"#!/bin/sh\necho second\n")
    assert sandbox.run(role, "test -x script.sh")['exit_code'] == 0
