import io
import json
import shutil
from types import SimpleNamespace

import pytest

from collaboration_runtime import validation_runner
from collaboration_runtime.validation_tools import assertion_evidence


def test_empty_assertion_report_is_not_a_test():
    result = {"execution_status": "exited", "process_started": True,
              "stdout": "HARNESS_ASSERTIONS " + json.dumps({"total": 0, "passed": 0, "failed": 0, "assertions": []}),
              "stderr": ""}
    assert assertion_evidence(result, "test", [])['status'] != 'passed'


def test_probe_and_nonempty_reports_keep_their_distinct_meanings():
    base = {"execution_status": "exited", "process_started": True, "stdout": "", "stderr": ""}
    assert assertion_evidence(base, "probe", [])['status'] == 'not_required'
    report = {"total": 1, "passed": 1, "failed": 0,
              "assertions": [{"id": "check", "passed": True}]}
    result = {**base, "stdout": "HARNESS_ASSERTIONS " + json.dumps(report)}
    assert assertion_evidence(result, "test", ["check"])['status'] == 'passed'
    report["total"] = 0
    result["stdout"] = "HARNESS_ASSERTIONS " + json.dumps(report)
    assert assertion_evidence(result, "test", ["check"])['status'] == 'invalid'


def test_test_mode_uses_strict_shell_and_probe_preserves_shell(monkeypatch):
    calls = []
    monkeypatch.setattr(shutil, "which", lambda name: "/bin/bash" if name == "bash" else None)
    monkeypatch.setattr(validation_runner.subprocess, "Popen", lambda args, **kw: (
        calls.append(args) or SimpleNamespace(pid=42, stdout=io.BytesIO(), stderr=io.BytesIO(),
                                               returncode=0, wait=lambda **kw: 0)))
    monkeypatch.setattr(validation_runner, "stop_group", lambda process: None)
    validation_runner.run_command("false | cat; echo done", 1, "test")
    validation_runner.run_command("false | cat", 1, "probe")
    assert calls[0] == ["/bin/bash", "-eo", "pipefail", "-c", "false | cat; echo done"]
    assert calls[1] == ["/bin/sh", "-c", "false | cat"]


def test_test_mode_without_bash_fails_closed(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(validation_runner.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("must not execute"))
    result = validation_runner.run_command("false | cat", 1, "test")
    assert result["execution_status"] == "startup_failed"
    assert result["process_started"] is False


@pytest.mark.parametrize("output", [
    "============================= no tests ran in 0.01s =============================",
    "========================= 1 failed, 2 passed in 0.10s ==========================",
    "Ran 0 tests in 0.000s\n\nOK",
    "Ran 3 tests in 0.010s\n\nFAILED (failures=1)",
    "TAP version 13\n1..0\n# tests 0\n# pass 0\n# fail 0",
    "TAP version 13\n1..2\n# tests 2\n# pass 1\n# fail 1",
])
def test_framework_failure_or_zero_cannot_contradict_success_report(output):
    report = {"total": 1, "passed": 1, "failed": 0, "assertions": [{"id": "check", "passed": True}]}
    result = {"execution_status": "exited", "process_started": True,
              "stdout": "HARNESS_ASSERTIONS " + json.dumps(report), "stderr": output}
    assert assertion_evidence(result, "test", ["check"])["status"] != "passed"


@pytest.mark.parametrize("output", ["0 tests", "failed: 1", "we ran 0 tests in theory",
    "========================= 2 passed in 0.10s =========================",
    "Ran 2 tests in 0.010s\n\nOK", "TAP version 13\n1..2\n# tests 2\n# pass 2\n# fail 0"])
def test_custom_text_and_successful_framework_output_are_allowed(output):
    report = {"total": 1, "passed": 1, "failed": 0, "assertions": [{"id": "check", "passed": True}]}
    result = {"execution_status": "exited", "process_started": True,
              "stdout": output + "\nHARNESS_ASSERTIONS " + json.dumps(report), "stderr": ""}
    assert assertion_evidence(result, "test", ["check"])["status"] == "passed"


@pytest.mark.parametrize("output", [
    "no tests ran in 0.01s",
    "1 failed, 2 passed in 0.10s",
    "1 failed, 2 deselected in 0.10s",
    "1 skipped, 2 deselected in 0.10s",
    "2 deselected in 0.10s",
    "Ran 2 tests in 0.005s\n\nOK (skipped=2)",
    "TAP version 13\n1..2\n# tests 2\n# pass 0\n# fail 0\n# skipped 2",
    "TAP version 13\n1..2\n# tests 2\n# pass 1\n# fail 0\n# cancelled 1",
    "ℹ tests 2\nℹ suites 0\nℹ pass 0\nℹ fail 0\nℹ skipped 2",
    "ℹ tests 0\nℹ suites 0\nℹ pass 0\nℹ fail 0\nℹ duration_ms 1.2",
    "ℹ tests 2\nℹ suites 0\nℹ pass 1\nℹ fail 1\nℹ duration_ms 5.2",
])
def test_no_successful_tests_or_conflicting_framework_summaries_are_rejected(output):
    report = {"total": 1, "passed": 1, "failed": 0, "assertions": [{"id": "check", "passed": True}]}
    result = {"execution_status": "exited", "process_started": True,
              "stdout": output + "\nHARNESS_ASSERTIONS " + json.dumps(report), "stderr": ""}
    assert assertion_evidence(result, "test", ["check"])["status"] == "invalid"


@pytest.mark.parametrize("output", [
    "1 passed, 2 deselected in 0.10s",
    "1 passed, 1 skipped, 2 warnings in 0.10s",
    "Ran 2 tests in 0.005s\n\nOK (skipped=1)",
    "TAP version 13\n1..2\n# tests 2\n# pass 1\n# fail 0\n# skipped 1",
])
def test_partial_framework_skips_do_not_invalidate_successful_checks(output):
    report = {"total": 1, "passed": 1, "failed": 0, "assertions": [{"id": "check", "passed": True}]}
    result = {"execution_status": "exited", "process_started": True,
              "stdout": output + "\nHARNESS_ASSERTIONS " + json.dumps(report), "stderr": ""}
    assert assertion_evidence(result, "test", ["check"])["status"] == "passed"
