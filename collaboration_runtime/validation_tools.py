"""Evaluate declared validation evidence independently of the sandbox script."""
import hashlib
import json
import re
from pathlib import Path


ASSERTION_PREFIX = "HARNESS_ASSERTIONS "
ASSERTION_FORMAT = ('Print exactly one stdout line HARNESS_ASSERTIONS {"total":1,"passed":1,"failed":0,'
                    '"assertions":[{"id":"check-id","passed":true}]}. Include each declared assertion ID once '
                    'with its actual boolean outcome and consistent counts. Exit zero only on successful tests.')
VALIDATION_RUNNER = Path(__file__).with_name("validation_runner.py").read_text(encoding="utf-8")


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate report key")
        result[key] = value
    return result


_PYTEST_COUNT = r"\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?|rerun)"
_PYTEST_SUMMARY = re.compile(
    rf"(?:=+\s*)?(no tests ran|{_PYTEST_COUNT}(?:, {_PYTEST_COUNT})*)"
    r"\s+in\s+\d+(?:\.\d+)?s(?:\s+\([^\n]*\))?(?:\s*=+)?"
)


def _framework_conflict(output):
    """Reject failed or wholly skipped runs when a recognized summary contradicts the adapter."""
    output = re.sub(r"\x1b\[[0-9;]*m", "", output).replace("\r\n", "\n")
    for line in output.splitlines():
        match = _PYTEST_SUMMARY.fullmatch(line.strip())
        if not match:
            continue
        counts = re.findall(r"(\d+) (\w+)", match.group(1))
        if any(int(n) > 0 and key in ("failed", "error", "errors") for n, key in counts):
            return True
        if not any(int(n) > 0 and key in ("passed", "xpassed") for n, key in counts):
            return True
    for match in re.finditer(
        r"(?m)^Ran (\d+) tests? in [\d.]+s\s*\n\s*(OK(?: \([^\n]*\))?|FAILED \([^\n]*\))\s*$", output
    ):
        total, verdict = match.groups()
        skipped = re.search(r"skipped=(\d+)", verdict)
        if verdict.startswith("FAILED") or int(total) <= (int(skipped.group(1)) if skipped else 0):
            return True
    if re.search(r"(?m)^TAP version 13\s*$", output):
        counts = re.findall(r"(?m)^# (tests|pass|fail|cancelled) (\d+)\s*$", output)
        if {"tests", "fail"} <= {key for key, _ in counts} and any(
            (int(n) == 0 if key in ("tests", "pass") else int(n) > 0) for key, n in counts
        ):
            return True
    for match in re.finditer(
        r"(?m)^ℹ tests (\d+)\nℹ suites \d+\nℹ pass (\d+)\nℹ fail (\d+)(?:\nℹ cancelled (\d+))?$", output
    ):
        total, passed, failed, cancelled = match.groups()
        if not int(total) or not int(passed) or int(failed) or int(cancelled or 0):
            return True
    return False


def assertion_evidence(result, mode, assertion_ids):
    evidence = {"expected_ids": assertion_ids}
    if result["execution_status"] != "exited":
        return {**evidence, "status": "not_run" if result["process_started"] is False else "incomplete"}
    if result.get("stdout_truncated") or result.get("stderr_truncated"):
        return {**evidence, "status": "invalid", "error": "command output is incomplete"}
    marker = ASSERTION_PREFIX.rstrip()
    reports = [line for line in result["stdout"].splitlines() if line == marker or line.startswith(ASSERTION_PREFIX)]
    stderr_report = any(line == marker or line.startswith(ASSERTION_PREFIX) for line in result["stderr"].splitlines())
    if mode == "probe" and not reports and not stderr_report:
        return {**evidence, "status": "not_required"}
    if mode == "test" and not reports and not stderr_report:
        return {**evidence, "status": "missing", "error": "declared assertion report is missing"}
    if mode != "test" or len(reports) != 1 or stderr_report:
        return {**evidence, "status": "invalid", "error": "expected exactly one stdout assertion report in test mode"}
    try:
        if not assertion_ids:
            raise ValueError
        report = json.loads(reports[0][len(ASSERTION_PREFIX):], object_pairs_hook=_unique_keys)
        if not isinstance(report, dict) or report.keys() != {"total", "passed", "failed", "assertions"}:
            raise ValueError
        if any(type(report[key]) is not int or report[key] < 0 for key in ("total", "passed", "failed")):
            raise ValueError
        checks = report["assertions"]
        if not isinstance(checks, list) or len(checks) != len(assertion_ids):
            raise ValueError
        observed = {}
        for check in checks:
            if (not isinstance(check, dict) or check.keys() != {"id", "passed"}
                    or not isinstance(check["id"], str) or type(check["passed"]) is not bool
                    or check["id"] in observed):
                raise ValueError
            observed[check["id"]] = check["passed"]
        passed = sum(observed.values())
        if (observed.keys() != set(assertion_ids) or report["total"] != len(observed)
                or report["passed"] != passed or report["failed"] != len(observed) - passed):
            raise ValueError
    except (ValueError, RecursionError):
        return {**evidence, "status": "invalid", "error": "assertion IDs, outcomes or summary counts are inconsistent"}
    if not report["failed"] and any(_framework_conflict(result[stream]) for stream in ("stdout", "stderr")):
        return {**evidence, "status": "invalid", "error": "test framework summary conflicts with assertion report"}
    return {**evidence, **report, "status": "failed" if report["failed"] else "passed"}


def execution_failure(status, *, process_started=None, timed_out=False, stderr="", error=None):
    result = {"execution_status": status, "process_started": process_started, "exit_code": None,
              "timed_out": timed_out, "stdout": "", "stderr": stderr,
              "inputs_verified": False, "inputs_unchanged": None}
    if error:
        result["error"] = error
    return result


def decode_process_receipt(stdout):
    """Reject ambiguous or incomplete container control records before evaluating assertions."""
    result = json.loads(stdout, object_pairs_hook=_unique_keys)
    if not isinstance(result, dict) or not isinstance(result.get("execution_status"), str) or result["execution_status"] not in {
        "exited", "timed_out", "startup_failed", "not_requested", "input_invalid", "package_invalid"
    }:
        raise ValueError("invalid validation process status")
    if (any(type(result.get(key)) is not bool for key in ("process_started", "timed_out", "inputs_verified",
                                                        "stdout_truncated", "stderr_truncated"))
            or any(not isinstance(result.get(key), str) for key in ("stdout", "stderr"))
            or "exit_code" not in result or (result["exit_code"] is not None and type(result["exit_code"]) is not int)
            or "inputs_unchanged" not in result or (result["inputs_unchanged"] is not None and type(result["inputs_unchanged"]) is not bool)):
        raise ValueError("invalid validation process receipt fields")
    return result


def validation_receipt(result, *, inputs, package, command, mode, assertion_ids, expected_exit_codes, image, timeout):
    status = result["execution_status"]
    assertions = assertion_evidence(result, mode, assertion_ids)
    if package is not None:
        result["package_verified"] = result.get("package_verified", False)
        result["package"] = {**package, "files": result.pop("package_files", [])}
    package_ok = package is None or result["package_verified"] is True
    inputs_ok = result["inputs_verified"] is True and result["inputs_unchanged"] is True
    passed = package_ok and inputs_ok and not result.get("cleanup_error") and (
        (command is None and status == "not_requested") or
        (result["process_started"] is True and status == "exited" and not result["timed_out"]
         and result["exit_code"] in expected_exit_codes and assertions["status"] in {"passed", "not_required"})
    )
    result.update({"passed": passed, "status": "passed" if passed else ("failed" if status == "exited" else status),
                   "inputs": inputs, "mode": mode if command is not None else "structural",
                   "assertions": assertions, "expected_exit_codes": expected_exit_codes,
                   "command_sha256": hashlib.sha256(command.encode("utf-8")).hexdigest() if command is not None else None,
                   "sandbox_image": image, "timeout_seconds": timeout})
    if assertions["status"] in {"missing", "invalid"}:
        result["next_action"] = ASSERTION_FORMAT if mode == "test" else "Use test mode and declare assertion IDs for a test report."
    if command is not None and "read-only file system" in result["stderr"].lower():
        guidance = "Use /scratch for generated files and writable copies; the validation input tree is read-only."
        result["next_action"] = " ".join(filter(None, [guidance, result.get("next_action")]))
    return result
