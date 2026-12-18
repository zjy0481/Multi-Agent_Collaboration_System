"""Validation evidence, version authorization and clean package execution."""
import asyncio
import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
from uuid import uuid4
import zipfile

import pytest

from collaboration_runtime.sandbox import DockerSandbox
from collaboration_runtime.workspace import WorkspaceService


pytestmark = pytest.mark.skipif(os.environ.get("RUN_DOCKER_TESTS") != "1", reason="requires local sandbox image")


def assertion_line(*checks, totals=None):
    results = [{"id": name, "passed": passed} for name, passed in checks]
    passed = sum(item["passed"] for item in results)
    return "HARNESS_ASSERTIONS " + json.dumps({"total": len(results), "passed": passed,
        "failed": len(results) - passed, "assertions": results, **(totals or {})})


def emit(*checks, totals=None):
    return "printf '%s\\n' '" + assertion_line(*checks, totals=totals) + "'"


@pytest.fixture
def service(tmp_path):
    sandbox = DockerSandbox(tmp_path / "sandbox")
    identities = {name: uuid4().hex for name in ("author", "reader", "outsider", "other_team")}
    team, other_team = uuid4().hex, uuid4().hex

    class Teams:
        def session(self, identity):
            if identity in identities.values():
                return {"team_id": other_team if identity == identities["other_team"] else team,
                        "workspace_id": "ws-" + identity, "prompt": "test"}

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    workspace = WorkspaceService(db, Teams(), sandbox, tmp_path / "artifacts")

    def publish(path, content, readers=("reader",)):
        return workspace.artifacts.publish(team_id=team, author_session_id=identities["author"],
            source_path=path, content=content, reader_session_ids=[identities[name] for name in readers])

    def call(name, *, actor="reader", **args):
        return asyncio.run(workspace.execute(identities.get(actor, actor), name, json.dumps(args)))

    try:
        yield workspace, sandbox, identities, publish, call
    finally:
        db.close()
        sandbox.cleanup(*["ws-" + identity for identity in identities.values()])


def unwrap(response):
    assert response["ok"], response
    return response["result"]


def test_validation_materializes_exact_versions_and_receipt(service, monkeypatch):
    _, sandbox, ids, publish, call = service
    monkeypatch.setenv("PRIVATE_TEST_CREDENTIAL", "fixture-secret")
    sandbox.write_bytes("ws-" + ids["reader"], "private.txt", b"private draft", mode="create")
    payload = b"approved version"
    artifact = publish("src/payload.txt", payload)
    report = assertion_line(("relative-input", True))
    source = publish("script.py", (
        "from pathlib import Path\nimport os\n"
        "assert Path('src/payload.txt').read_bytes() == b'approved version'\n"
        "assert not Path('private.txt').exists()\n"
        "assert not os.getenv('PRIVATE_TEST_CREDENTIAL')\n"
        "assert os.listdir('/sys/class/net') == ['lo']\n"
        "assert 'noexec' in next(l for l in Path('/proc/mounts').read_text().splitlines() if l.split()[1] == '/tmp')\n"
        "Path('/scratch/scratch').write_text('temporary')\n"
        f"print({report!r})\n").encode())
    result = unwrap(call("run_validation", inputs=[{"version_id": artifact["version_id"]},
        {"version_id": source["version_id"], "path": "check.py"}], command="python3 check.py",
        assertion_ids=["relative-input"]))
    assert result["passed"] and result["status"] == "passed", result
    assert result["process_started"] is True and result["exit_code"] == 0 and not result["timed_out"]
    assert result["assertions"]["status"] == "passed"
    assert result["inputs"][0]["path"] == "src/payload.txt"
    assert result["inputs"][0]["sha256"] == hashlib.sha256(payload).hexdigest()
    assert result["inputs"][1]["version_id"] == source["version_id"]
    assert result["command_sha256"] == hashlib.sha256(b"python3 check.py").hexdigest()
    assert result.get("image_id", "").startswith("sha256:") and len(result["image_id"]) == 71
    assert 60 <= result["timeout_seconds"] <= 90
    clean = unwrap(call("run_validation", inputs=[], mode="probe",
        command="test ! -e /scratch/scratch && test ! -e src && test ! -e private.txt"))
    assert clean["passed"], clean
    assert sandbox.read_bytes("ws-" + ids["reader"], "private.txt") == b"private draft"


@pytest.mark.parametrize(("command", "status"), [
    ("true", "missing"),
    (emit(("check", False)), "failed"),
    (emit(("check", True), totals={"failed": 1}), "invalid"),
    (emit(("wrong", True)), "invalid"),
    (emit(("check", True)) + "; " + emit(("check", True)), "invalid"),
    (emit(("check", True)) + "; echo HARNESS_ASSERTIONS", "invalid"),
    (emit(("check", True)) + "; python3 -c 'print(\"x\" * 70000)'", "invalid"),
])
def test_zero_exit_does_not_pass_without_consistent_declared_assertions(service, command, status):
    *_, call = service
    result = unwrap(call("run_validation", inputs=[], command=command, assertion_ids=["check"]))
    assert result["exit_code"] == 0 and result["process_started"] is True
    assert not result["passed"] and result["assertions"]["status"] == status, result


def test_validation_distinguishes_probe_exit_test_exit_and_timeout(service, monkeypatch):
    _, sandbox, _, _, call = service
    probe = unwrap(call("run_validation", inputs=[], command="exit 7", mode="probe", expected_exit_codes=[7]))
    assert probe["passed"] and probe["exit_code"] == 7 and probe["assertions"]["status"] == "not_required"
    failed = unwrap(call("run_validation", inputs=[], command=emit(("check", True)) + "; exit 7", assertion_ids=["check"]))
    assert not failed["passed"] and failed["exit_code"] == 7
    # Only shorten the internal fixed limit in the fixture, never through tool arguments.
    monkeypatch.setattr(sandbox, "VALIDATION_COMMAND_TIMEOUT", 1)
    timed = unwrap(call("run_validation", inputs=[], command="sleep 20 & wait", mode="probe"))
    assert not timed["passed"] and timed["timed_out"] and timed["process_started"] is True, timed
    assert timed["status"] == "timed_out" and "cleanup_error" not in timed
    containers = subprocess.run(["docker", "ps", "-a", "--filter", f"name={sandbox.prefix}-run-",
                                 "--format", "{{.Names}}"], capture_output=True, text=True, check=True, timeout=10)
    assert not containers.stdout.strip(), containers.stdout
    assert sandbox.timeout == 20
    assert not call("run_validation", inputs=[], mode="probe", command="true", timeout=400)["ok"]
    assert not call("run_validation", inputs=[], command="true")["ok"]


def test_validation_rejects_modified_relative_inputs(service):
    *_, publish, call = service
    source = publish("source.txt", b"original")
    raw = f"/inputs/{source['version_id']}/artifact"
    command = f"test -r {raw} && chmod u+w source.txt && printf changed > source.txt && " + emit(("check", True))
    result = unwrap(call("run_validation", inputs=[{"version_id": source["version_id"]}],
                         command=command, assertion_ids=["check"]))
    # The attempted mutation now fails during execution instead of being
    # discovered only after a successful command and changed digest.
    assert result["exit_code"] != 0 and result["assertions"]["status"] == "missing", result
    assert result["inputs_verified"] is True and result["inputs_unchanged"] is True and not result["passed"], result


def test_validation_outer_deadline_removes_the_disposable_container(service, monkeypatch):
    _, sandbox, _, _, call = service
    monkeypatch.setattr(sandbox, "VALIDATION_TIMEOUT", 2)
    result = unwrap(call("run_validation", inputs=[], mode="probe", command="sleep 60"))
    assert result["timed_out"] and not result["passed"] and result["status"] == "timed_out", result
    assert "cleanup_error" not in result
    containers = subprocess.run(["docker", "ps", "-a", "--filter", f"name={sandbox.prefix}-run-",
                                 "--format", "{{.Names}}"], capture_output=True, text=True, check=True, timeout=10)
    assert not containers.stdout.strip(), containers.stdout


def test_validation_reports_container_startup_failure(service, monkeypatch):
    _, sandbox, _, _, call = service
    monkeypatch.setattr(sandbox, "image", "validation-missing-" + uuid4().hex + ":local")
    result = unwrap(call("run_validation", inputs=[], mode="probe", command="true"))
    assert result["status"] == "startup_failed" and result["process_started"] is False
    assert result["exit_code"] is None and not result["passed"] and not result["timed_out"]


def test_validation_respects_version_acl_and_path_collisions(service):
    workspace, _, ids, publish, call = service
    grant = publish("one", b"authorized")
    hidden = publish("two", b"other", readers=("reader",))
    private = publish("private", b"private", readers=())
    args = {"mode": "probe", "command": "true"}
    denied = call("run_validation", inputs=[{"version_id": private["version_id"]}], **args)
    missing = call("run_validation", inputs=[{"version_id": uuid4().hex}], **args)
    assert denied == missing and not denied["ok"]
    assert not call("run_validation", actor="other_team", inputs=[{"version_id": grant["version_id"]}], **args)["ok"]
    for paths in (("../bad", "okay"), ("same", "same"), ("nested", "nested/child"), ("/tmp/evil", "okay")):
        result = call("run_validation", inputs=[{"version_id": grant["version_id"], "path": paths[0]},
            {"version_id": hidden["version_id"], "path": paths[1]}], **args)
        assert not result["ok"], result
    assistant = uuid4().hex
    workspace.install_assistant(workspace.assistant_details(parent_session_id=ids["reader"], session_id=assistant,
        scope_id="test-review", prompt="test", version_ids=[grant["version_id"]], allowed_tools=["run_validation"]))
    assert not call("run_validation", actor=assistant, inputs=[{"version_id": hidden["version_id"]}], **args)["ok"]
    assert unwrap(call("run_validation", actor=assistant, inputs=[{"version_id": grant["version_id"]}], **args))["passed"]
    assert not call("verify_package", actor=assistant, version_id=grant["version_id"], manifest=[])["ok"]


def archive(entries):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED) as package:
        for name, payload, mode in entries:
            member = zipfile.ZipInfo(name)
            member.create_system = 3
            member.external_attr = mode << 16
            member.compress_type = zipfile.ZIP_DEFLATED
            package.writestr(member, payload)
    return result.getvalue()


def test_verify_package_pins_manifest_and_executes_clean_unpack(service):
    *_, publish, call = service
    script = ("#!/bin/sh\nset -eu\ntest \"$(cat payload.txt)\" = approved\n" + emit(("exec", True)) + "\n").encode()
    payload = b"approved"
    source = publish("run.sh", script)
    data = publish("data/payload.txt", payload)
    bundle = publish("bundle.zip", archive([("run.sh", script, stat.S_IFREG | 0o755),
                                          ("payload.txt", payload, stat.S_IFREG | 0o644)]))
    manifest = [{"version_id": source["version_id"], "executable": True},
                {"version_id": data["version_id"], "path": "payload.txt"}]
    result = unwrap(call("verify_package", version_id=bundle["version_id"], manifest=manifest,
                         command="./run.sh", assertion_ids=["exec"]))
    assert result["package_verified"] and result["passed"] and result["process_started"], result
    assert result["package"]["version_id"] == bundle["version_id"]
    assert result["package"]["files"][0]["path"] == "run.sh"
    assert result["package"]["files"][0]["executable"] is True
    structural = unwrap(call("verify_package", version_id=bundle["version_id"], manifest=manifest))
    assert structural["package_verified"] and structural["passed"] and structural["process_started"] is False
    bad = unwrap(call("verify_package", version_id=bundle["version_id"], manifest=manifest,
                      command="false", mode="probe"))
    assert bad["package_verified"] and not bad["passed"] and bad["exit_code"] == 1


@pytest.mark.parametrize("kind", ["traversal", "absolute", "symlink", "extra", "hash", "missing", "permission", "oversized", "case_collision"])
def test_verify_package_rejects_untrusted_zip_before_command(service, kind):
    *_, publish, call = service
    data = publish("a.txt", b"expected")
    regular = stat.S_IFREG | 0o644
    entries = [("a.txt", b"expected", regular)]
    if kind == "traversal":
        entries.append(("../escape", b"x", regular))
    elif kind == "absolute":
        entries.append(("/tmp/escape", b"x", regular))
    elif kind == "symlink":
        entries = [("a.txt", b"expected", stat.S_IFLNK | 0o777)]
    elif kind == "extra":
        entries.append(("surprise", b"x", regular))
    elif kind == "hash":
        entries = [("a.txt", b"different", regular)]
    elif kind == "missing":
        entries = []
    elif kind == "permission":
        entries = [("a.txt", b"expected", stat.S_IFREG | 0o755)]
    elif kind == "oversized":
        entries = [("a.txt", b"x" * (1024 * 1024 + 1), regular)]
    elif kind == "case_collision":
        entries.append(("A.txt", b"expected", regular))
    bundle = publish("bundle.zip", archive(entries))
    result = unwrap(call("verify_package", version_id=bundle["version_id"], manifest=[{"version_id": data["version_id"]}],
                         command="printf 'must not execute'", mode="probe"))
    assert not result["package_verified"] and not result["passed"] and result["process_started"] is False, result
    assert "must not execute" not in result["stdout"]


def test_package_manifest_requires_authorized_exact_versions(service):
    *_, publish, call = service
    source = publish("private.txt", b"sensitive", readers=())
    bundle = publish("bundle.zip", archive([("private.txt", b"sensitive", stat.S_IFREG | 0o644)]))
    denied = call("verify_package", version_id=bundle["version_id"], manifest=[{"version_id": source["version_id"]}])
    missing = call("verify_package", version_id=bundle["version_id"], manifest=[{"version_id": uuid4().hex}])
    assert not denied["ok"] and denied == missing
    # Prove this denial actually exercises a registered tool.
    own = unwrap(call("verify_package", actor="author", version_id=bundle["version_id"], manifest=[{"version_id": source["version_id"]}]))
    assert own["passed"]


def test_command_explains_missing_input_and_temporary_directory(service):
    *_, publish, call = service
    version = publish("example.txt", b"hello")
    missing = unwrap(call("run_command", command=f"cat /inputs/{version['version_id']}/artifact"))
    assert missing["exit_code"] != 0
    assert "artifact_version_ids" in missing["next_action"]
    gone = unwrap(call("run_command", command="cat /tmp/previous-command.txt"))
    assert gone["exit_code"] != 0 and "/tmp" in gone["next_action"] and "workspace" in gone["next_action"]


def test_pipeline_and_empty_test_discovery_cannot_pass_with_a_green_line(service):
    *_, call = service
    green = emit(("canary", True))
    args = {"inputs": [], "assertion_ids": ["canary"]}
    pipeline = unwrap(call("run_validation", **args, command=f"false | cat; {green}"))
    assert not pipeline["passed"] and pipeline["exit_code"] != 0
    empty = unwrap(call("run_validation", **args, command=f"python3 -m unittest discover; {green}"))
    assert not empty["passed"] and "Ran 0 tests" in empty["stderr"]
    skipped_suite = (
        "python3 -c 'import unittest\n"
        "class Checks(unittest.TestCase):\n"
        "    @unittest.skip(\"unavailable\")\n"
        "    def test_missing(self): pass\n"
        "unittest.main()'"
    )
    skipped = unwrap(call("run_validation", **args, command=f"{skipped_suite}; {green}"))
    assert skipped["exit_code"] == 0 and "skipped=1" in skipped["stderr"] and not skipped["passed"]
    good = unwrap(call("run_validation", **args, command=f"printf 'pass' | grep -q pass; {green}"))
    assert good["passed"] and good["assertions"]["status"] == "passed"
    probe = unwrap(call("run_validation", inputs=[], command="false | cat", mode="probe"))
    assert probe["passed"] and probe["assertions"]["status"] == "not_required"
