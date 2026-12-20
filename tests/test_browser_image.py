import hashlib
import os
from pathlib import Path
import subprocess
from unittest.mock import MagicMock, call

import pytest

from collaboration_runtime.sandbox import DockerSandbox, SandboxError

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "collaboration-browser:harness-test"


@pytest.mark.skipif(os.environ.get("RUN_BROWSER_IMAGE_TEST") != "1", reason="explicit Docker opt-in required")
def test_browser_smoke_in_isolated_sandbox(tmp_path):
    inspected = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, text=True)
    assert inspected.returncode == 0, "browser image must be built before smoke test"
    sandbox = DockerSandbox(tmp_path / "state", browser_image=IMAGE)
    path = ROOT / "docker/browser/smoke.py"
    smoke = path.read_bytes()
    version_id = "d" * 32
    entry = {"version_id": version_id, "path": "smoke.py", "sha256": hashlib.sha256(smoke).hexdigest(),
             "size": len(smoke), "executable": False}
    result = sandbox.run_validation(
        "tester", inputs={version_id: path}, manifest=[entry], command="python3 -I smoke.py",
        mode="test", browser=True, assertion_ids=["booking", "conflict"], expected_exit_codes=[0],
    )
    assert not result["timed_out"], result
    assert result["exit_code"] == 0, result.get("stderr", "")[-2400:] or result
    assert result["passed"] and result["inputs_unchanged"], (result["stderr"], result["stdout"])
    assert result["assertions"]["status"] == "passed"
    assert result["sandbox_image"] == IMAGE




@pytest.mark.parametrize("cleaned", [True, False])
def test_invalid_export_transport_or_unclean_volume_never_writes_workspace(tmp_path, monkeypatch, cleaned):
    sandbox = DockerSandbox(tmp_path, browser_image=IMAGE)
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    transfer = {"data": png, "path": "../outside.png"} if cleaned else {"data": png}
    phases = iter([
        {"execution_status": "not_requested", "inputs_verified": True, "inputs_unchanged": True},
        {"execution_status": "exited", "process_started": True, "timed_out": False, "exit_code": 0,
         "inputs_verified": True, "inputs_unchanged": True, "stdout": "", "stderr": "", "_export_data": [transfer]},
    ])
    monkeypatch.setattr(sandbox, "_validation_image_id", lambda image: "sha256:" + "e" * 64)
    monkeypatch.setattr(sandbox, "_execute", lambda *args, **kwargs: next(phases))
    monkeypatch.setattr(sandbox, "_validation_phase_result", lambda result: result)
    monkeypatch.setattr(sandbox, "_remove_validation_volume", lambda volume: cleaned)
    monkeypatch.setattr(sandbox, "write_bytes", lambda *args, **kwargs: pytest.fail("unexpected write"))
    result = sandbox.run_validation("tester", inputs={}, manifest=[], command="true", browser=True,
                                    mode="probe", assertion_ids=[], expected_exit_codes=[0], exports=["capture.png"])
    assert result["passed"] is cleaned and not result["exports_complete"]
    assert result["exports"] == [{"path": "capture.png", "status": "invalid_transfer" if cleaned else "unavailable"}]
    assert png not in str(result) and "outside.png" not in str(result)


def test_browser_profile_requires_opt_in_and_preserves_normal_sandbox(tmp_path):
    default = DockerSandbox(tmp_path / "default")
    with pytest.raises(SandboxError, match="browser image"):
        default.run_validation("tester", browser=True, inputs={}, manifest=[], command="true",
                               mode="probe", assertion_ids=[], expected_exit_codes=[0])

    sandbox = DockerSandbox(tmp_path / "enabled", browser_image=IMAGE)
    for ephemeral, browser, limit in ((False, False, "64"), (True, False, "64"), (True, True, "96")):
        args = sandbox._base("tester", "isolated", False, {}, ephemeral_workspace=ephemeral, browser=browser)
        assert args[args.index("--pids-limit") + 1] == limit
        assert args[args.index("--memory") + 1] == "256m"
        assert args[args.index("--network") + 1] == "none"
        assert "--read-only" in args
    with pytest.raises(SandboxError):
        sandbox._execute("tester", ["true"], browser=True)


def pending_creation(monkeypatch, replies):
    process = MagicMock()
    process.__enter__.return_value = process
    process.returncode = 0
    process.communicate.side_effect = replies

    def create(args, **kwargs):
        assert args[:2] == ["docker", "create"], "Docker must not start the command"
        return process

    monkeypatch.setattr(subprocess, "Popen", create)
    return process


@pytest.mark.parametrize("remaining", [50, 2, 0])
def test_create_uses_remaining_validation_time_without_starting_past_deadline(tmp_path, monkeypatch, remaining):
    import time

    sandbox = DockerSandbox(tmp_path, browser_image=IMAGE)
    start = time.monotonic()
    removed = []
    process = pending_creation(monkeypatch, [(b"f" * 64, b"")])
    monkeypatch.setattr(sandbox, "_remove_container", lambda cid: removed.append(cid) or True)
    with monkeypatch.context() as clock:
        ticks = iter([start, start])
        clock.setattr(time, "monotonic", lambda: next(ticks, start + remaining + 1))
        result = sandbox._execute("tester", ["true"], inputs={}, validation=True, browser=True,
                                  deadline=start + remaining)
    assert result["timed_out"] and "cleanup_error" not in result
    assert sandbox._validation_phase_result(result)["process_started"] is False
    assert process.communicate.call_args_list == ([call(timeout=remaining)] if remaining else [])
    assert removed == (["f" * 64] if remaining else [])


def test_slow_create_timeout_cannot_be_mistaken_for_a_validation_receipt(tmp_path, monkeypatch):
    sandbox = DockerSandbox(tmp_path, browser_image=IMAGE)
    scans = []

    expired = subprocess.TimeoutExpired("docker create", 2)
    process = pending_creation(monkeypatch, [expired, expired, (b"", b"")])
    monkeypatch.setattr(sandbox, "_validation_image_id", lambda image: "sha256:" + "e" * 64)
    monkeypatch.setattr(sandbox, "_remove_pending_creation", lambda name: scans.append(name) or True)
    monkeypatch.setattr(sandbox, "_remove_validation_volume", lambda volume: True)
    result = sandbox.run_validation("tester", inputs={}, manifest=[], command="true", browser=True,
                                    mode="probe", assertion_ids=[], expected_exit_codes=[0])
    assert result["timed_out"] and result["process_started"] is False
    assert not result["passed"] and result.get("cleanup_error")
    assert len(scans) == 1 and scans[0].startswith(sandbox.prefix + "-run-")
    process.kill.assert_called_once()


def test_deadline_during_creation_only_waits_for_the_container_id_to_remove_it(tmp_path, monkeypatch):
    sandbox = DockerSandbox(tmp_path, browser_image=IMAGE)
    process = pending_creation(monkeypatch, [
        subprocess.TimeoutExpired("docker create", 2), (b"f" * 64, b""),
    ])
    removed = []
    monkeypatch.setattr(sandbox, "_remove_container", lambda cid: removed.append(cid) or True)
    result = sandbox._execute("tester", ["true"], inputs={}, validation=True, browser=True)
    assert result["timed_out"] and result["process_started"] is False
    assert "cleanup_error" not in result
    assert removed == ["f" * 64]
    assert process.communicate.call_count == 2
    assert process.communicate.call_args == call(timeout=5)
    process.kill.assert_not_called()


@pytest.mark.parametrize(("exit_code", "output"), [(1, b""), (0, b"truncated")])
def test_late_create_without_a_reliable_id_keeps_cleanup_uncertain(tmp_path, monkeypatch, exit_code, output):
    sandbox = DockerSandbox(tmp_path, browser_image=IMAGE)
    process = pending_creation(monkeypatch, [subprocess.TimeoutExpired("docker create", 2), (output, b"")])
    process.returncode = exit_code
    scans = []
    monkeypatch.setattr(sandbox, "_remove_pending_creation", lambda name: scans.append(name) or True)
    result = sandbox._execute("tester", ["true"], inputs={}, validation=True, browser=True)
    assert result["timed_out"] and result["process_started"] is False
    assert result.get("cleanup_error")
    assert len(scans) == 1 and scans[0].startswith(sandbox.prefix + "-run-")
    process.kill.assert_not_called()
