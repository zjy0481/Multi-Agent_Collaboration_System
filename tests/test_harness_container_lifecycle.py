"""Regression tests for immutable validation inputs and container cancellation."""
import asyncio
import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import threading
from uuid import uuid4
import zipfile

import pytest

from collaboration_runtime.runtime import Runtime
from collaboration_runtime.sandbox import DockerSandbox, SandboxError, sandbox_cancellation
from collaboration_runtime.workspace import WorkspaceService

pytestmark = pytest.mark.skipif(os.environ.get("RUN_DOCKER_TESTS") != "1",
                                reason="requires local sandbox image")


@pytest.fixture
def lifecycle(tmp_path):
    sandbox = DockerSandbox(tmp_path / "sandbox", timeout=12)
    team, parent = uuid4().hex, uuid4().hex

    class Teams:
        def session(self, session_id):
            if session_id == parent:
                return {"team_id": team, "workspace_id": "ws-" + parent, "prompt": "test"}

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    workspace = WorkspaceService(db, Teams(), sandbox, tmp_path / "artifacts")
    assistant = uuid4().hex
    details = workspace.assistant_details(parent_session_id=parent, session_id=assistant,
        scope_id="test-scope", prompt="test", version_ids=[],
        allowed_tools=["run_command", "run_validation"])
    workspace.install_assistant(details)
    try:
        yield sandbox, workspace, parent, assistant
    finally:
        db.close()
        sandbox.cleanup("ws-" + parent, details["workspace_id"])


@pytest.mark.parametrize("packaged", [False, True])
def test_validation_input_contents_modes_and_paths_are_immutable_during_command(lifecycle, tmp_path, packaged):
    sandbox, _, _, _ = lifecycle
    source = b"#!/bin/sh\nprintf 'original'"
    version = uuid4().hex
    source_path = tmp_path / "source"
    source_path.write_bytes(source)
    manifest = [{"version_id": version, "path": "src/run.sh",
                 "sha256": hashlib.sha256(source).hexdigest(), "size": len(source), "executable": True}]
    package = None
    mounts = {version: source_path}
    if packaged:
        with io.BytesIO() as output:
            with zipfile.ZipFile(output, "w") as archive:
                info = zipfile.ZipInfo("src/run.sh")
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o755) << 16
                archive.writestr(info, source)
            payload = output.getvalue()
        package_path = tmp_path / "bundle"
        package_path.write_bytes(payload)
        package_id = uuid4().hex
        package = {"version_id": package_id, "size": len(payload), "source_path": "bundle.zip",
                   "sha256": hashlib.sha256(payload).hexdigest()}
        mounts = {package_id: package_path}
    # Attempt attacks that restore every final byte and mode, so an end-of-run
    # digest alone cannot distinguish this altered execution from a valid check.
    command = """python3 - <<'PY'
import os
from pathlib import Path
import subprocess
import threading
path = Path('src/run.sh')
original = path.read_bytes()
attacks = []
def attempt(action, restore):
    try:
        action()
    except OSError:
        attacks.append(False)
    else:
        attacks.append(True)
        restore()
attempt(lambda: path.chmod(0o755), lambda: path.chmod(0o555))
def edit():
    path.chmod(0o755)
    path.write_bytes(b'altered')
def restore():
    path.write_bytes(original)
    path.chmod(0o555)
attempt(edit, restore)
attempt(lambda: path.rename('src/other.sh'), lambda: Path('src/other.sh').rename(path))
attempt(lambda: Path('src').rename('other'), lambda: Path('other').rename('src'))
assert not any(attacks), attacks
assert subprocess.check_output(['./src/run.sh']) == b'original'
assert path.read_bytes() == original and path.stat().st_mode & 0o777 == 0o555
scratch = Path('/scratch/test')
scratch.write_text('temporary')
assert scratch.read_text() == 'temporary'
PY"""
    result = sandbox.run_validation("tester", inputs=mounts, manifest=manifest, package=package,
        command=command, mode="probe", assertion_ids=[], expected_exit_codes=[0])
    assert result["passed"], (result["stderr"], result["inputs_unchanged"])
    assert result["inputs_unchanged"] is True
    assert not own_validation_volumes(sandbox)


def own_containers(sandbox):
    result = subprocess.run(["docker", "ps", "-a", "--filter", f"name={sandbox.prefix}-run-",
                             "--format", "{{.Names}}"], capture_output=True, text=True, check=True, timeout=5)
    return result.stdout.splitlines()


def own_validation_volumes(sandbox):
    result = subprocess.run(["docker", "volume", "ls", "--filter", f"name={sandbox.prefix}-validation-",
                             "--format", "{{.Name}}"], capture_output=True, text=True, check=True, timeout=5)
    return result.stdout.splitlines()


def user_command_active(sandbox):
    # The marker is created by the actual shell, rather than merely detecting
    # a created container or the trusted validation preparation phase.
    return any(subprocess.run(["docker", "exec", name, "test", "-f", "/tmp/lifecycle-started"],
                              capture_output=True, timeout=5).returncode == 0
               for name in own_containers(sandbox))


@pytest.mark.parametrize(("tool", "revoked"), [("run_command", False), ("run_command", True),
                                               ("run_validation", False), ("run_validation", True)])
def test_active_container_is_removed_when_call_is_cancelled_or_revoked(lifecycle, tool, revoked):
    sandbox, workspace, parent, assistant = lifecycle

    async def scenario():
        arguments = {"command": "touch /tmp/lifecycle-started && sleep 9"}
        if tool == "run_validation":
            arguments.update(inputs=[], mode="probe")
        call = asyncio.create_task(workspace.execute(assistant if revoked else parent, tool, json.dumps(arguments)))
        try:
            for _ in range(60):
                if await asyncio.to_thread(user_command_active, sandbox):
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("test container did not start")
            if revoked:
                workspace.revoke_assistant(assistant)
                done, _ = await asyncio.wait([call], timeout=4)
                assert call in done, "revoked execution continued running"
                assert not call.result()["ok"]
            else:
                call.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await call
            assert not await asyncio.to_thread(own_containers, sandbox), "cancelled container was still present"
            assert not await asyncio.to_thread(own_validation_volumes, sandbox)
        finally:
            if not call.done():
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)

    asyncio.run(scenario())



@pytest.mark.parametrize(("tool", "arguments"), [
    ("run_command", {"command": "sleep 3"}),
    ("read_file", {"path": "missing.txt"}),
    ("create_file", {"path": "draft.txt", "content": "cancelled"}),
    ("run_validation", {"inputs": [], "command": "true", "mode": "probe"}),
])
def test_cancellation_waits_for_docker_creation_race(lifecycle, monkeypatch, tool, arguments):
    sandbox, workspace, parent, _ = lifecycle
    entering, release = threading.Event(), threading.Event()
    popen = subprocess.Popen

    def pause_creation(args, *positional, **options):
        if args[:2] in (["docker", "run"], ["docker", "create"]):
            entering.set()
            assert release.wait(10), "test did not release Docker creation"
        return popen(args, *positional, **options)

    monkeypatch.setattr(subprocess, "Popen", pause_creation)

    async def scenario():
        call = asyncio.create_task(workspace.execute(parent, tool, json.dumps(arguments)))
        try:
            assert await asyncio.to_thread(entering.wait, 5)
            call.cancel()
            await asyncio.sleep(0.1)
            premature = call.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await call
            assert not premature, "caller finished before the pending Docker creation was reconciled"
            assert not await asyncio.to_thread(own_containers, sandbox)
        finally:
            release.set()
            await asyncio.gather(call, return_exceptions=True)

    asyncio.run(scenario())


def test_validation_revoked_during_create_never_starts_the_command(lifecycle, monkeypatch):
    sandbox, workspace, _, assistant = lifecycle
    entering = threading.Event()
    signalled, started = [], []
    popen = subprocess.Popen

    def wait_for_revoke(args, *other, **options):
        if args[:2] == ["docker", "create"]:
            event = sandbox_cancellation.get()
            entering.set()
            signalled.append(event.wait(10))
        if args[:2] == ["docker", "start"]:
            started.append(args[-1])
        return popen(args, *other, **options)

    monkeypatch.setattr(subprocess, "Popen", wait_for_revoke)

    async def scenario():
        payload = json.dumps({"inputs": [], "mode": "probe", "command": "true"})
        call = asyncio.create_task(workspace.execute(assistant, "run_validation", payload))
        try:
            assert await asyncio.to_thread(entering.wait, 8)
            workspace.revoke_assistant(assistant)
            result = await asyncio.wait_for(call, timeout=30)
            assert not result["ok"]
        finally:
            if not call.done():
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)

    asyncio.run(scenario())
    assert signalled == [True] and not started
    assert not own_containers(sandbox) and not own_validation_volumes(sandbox)


def test_cancelling_one_call_does_not_remove_another_container(lifecycle):
    sandbox, workspace, parent, _ = lifecycle

    async def scenario():
        first = asyncio.create_task(workspace.execute(parent, "run_command", json.dumps({"command": "sleep 9"})))
        second = asyncio.create_task(workspace.execute(parent, "run_command",
                                                       json.dumps({"command": "sleep 5; echo sibling"})))
        try:
            for _ in range(60):
                if len(await asyncio.to_thread(own_containers, sandbox)) == 2:
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("independent test containers did not coexist")
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            result = await second
            assert result["ok"] and result["result"]["exit_code"] == 0, result
            assert result["result"]["stdout"].strip() == "sibling"
            assert not await asyncio.to_thread(own_containers, sandbox)
        finally:
            for call in (first, second):
                if not call.done():
                    call.cancel()
            await asyncio.gather(first, second, return_exceptions=True)

    asyncio.run(scenario())

def test_command_startup_failure_keeps_sandbox_error_and_no_container(lifecycle, monkeypatch):
    sandbox, _, parent, _ = lifecycle
    normal = sandbox.run("ws-" + parent, "exit 7")
    assert normal["exit_code"] == 7 and not normal["timed_out"]
    monkeypatch.setattr(sandbox, "image", "missing-lifecycle-" + uuid4().hex + ":local")
    with pytest.raises(SandboxError, match="startup failed"):
        sandbox.run("ws-" + parent, "true")
    assert not own_containers(sandbox)


def test_legacy_runtime_cancellation_waits_for_container_cleanup(lifecycle, tmp_path):
    sandbox = lifecycle[0]

    async def scenario():
        runtime = Runtime(None, sandbox, tmp_path / "legacy.sqlite3")
        call = asyncio.create_task(runtime._execute_tool(
            "developer", None, "command", "run_command",
            json.dumps({"command": "touch /tmp/lifecycle-started && sleep 9"}), None, False))
        try:
            for _ in range(60):
                if await asyncio.to_thread(user_command_active, sandbox):
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("legacy command did not start")
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            assert not await asyncio.to_thread(own_containers, sandbox)
        finally:
            if not call.done():
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)
            await runtime.close()

    try:
        asyncio.run(scenario())
    finally:
        sandbox.cleanup()
