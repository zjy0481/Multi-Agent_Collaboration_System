"""Safe, bounded telemetry and evidence attached by the host."""
import math


def request_profile(payload):
    if not payload:
        return None
    purpose = payload["delivery"]["purpose"]
    work = payload.get("work_purpose", purpose)
    if (payload.get("recheck") or payload.get("review_request") or payload.get("candidate_delivery")
            or work in {"goal.active", "goal.plan", "task.replan"}
            or (purpose == "clarification.resume" and not payload.get("work_purpose")
                and payload.get("source_message", {}).get("kind") == "assignment")
            or (purpose == "message" and payload["message"]["kind"] == "assignment")
            or work in {"task.assigned", "task.ready", "task.updated", "task.returned"}):
        return "work"
    if purpose in {"goal.terminal", "goal.close_ready",
                   "delegation.proposal", "task.approved", "git.result",
                   "clarification.resume", "message.correction", "clarification.correction"}:
        return "coordination"
    return None


STREAM_TIMINGS = ("headers_ms", "first_output_ms", "first_reasoning_ms", "first_answer_ms", "first_tool_ms",
                  "max_silence_ms", "last_output_ms", "done_ms")


def safe_attempt(record):
    """Never log prompts, response bodies, headers or arbitrary provider fields."""
    allowed = {"http_error", "success", "cancelled", "timeout", "decision_timeout", "request_error", "stream_error"}
    usage = record["usage"] if isinstance(record.get("usage"), dict) else {}
    result = {"usage": {key: usage[key] for key in (
        "prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens"
    ) if type(usage.get(key)) is int and 0 <= usage[key] < 2**63}}
    result["outcome"] = record["status"] if isinstance(record.get("status"), str) and record["status"] in allowed else "unknown"
    for key in ("attempt", "duration_ms", "decision_timeout_ms", "decision_remaining_ms", "http_status",
                "retry_after_seconds", "request_wait_ms", "response_handling_ms"):
        value = record.get(key)
        if type(value) in (int, float) and 0 <= value < 2**63 and math.isfinite(value):
            result[key] = value
    result.update(safe_stream_metrics(record))
    return result


def safe_stream_metrics(record):
    result = {key: record[key] for key in STREAM_TIMINGS
              if type(record.get(key)) in (int, float) and 0 <= record[key] < 2**63}
    for key in ("streamed", "repetitive"):
        if type(record.get(key)) is bool:
            result[key] = record[key]
    if record.get("timeout_phase") in ("connect", "write", "first_output", "idle"):
        result["timeout_phase"] = record["timeout_phase"]
    if record.get("stream_failure") in ("length", "unexpected_eof", "invalid_response", "disconnected"):
        result["stream_failure"] = record["stream_failure"]
    return result


def command_timing(name, value):
    fields = {k: value[k] for k in ("exit_code", "timed_out") if k in value}
    if name in ("run_validation", "verify_package") and value.get("mode") in ("probe", "test"):
        fields["validation_mode"] = value["mode"]
    if value.get("timed_out"):
        outcome = "timeout"
    elif value.get("cleanup_error"):
        outcome = "cleanup_failed"
    elif name == "run_command":
        outcome = "exited" if value.get("exit_code") == 0 else "nonzero_exit"
    elif value.get("passed") is True:
        outcome = "passed"
    elif not value.get("inputs_verified") or not value.get("inputs_unchanged"):
        outcome = "inputs_invalid"
    elif name == "verify_package" and not value.get("package_verified"):
        outcome = "package_invalid"
    elif not value.get("process_started"):
        outcome = "not_started"
    elif value.get("exit_code") not in value.get("expected_exit_codes", [0]):
        outcome = "nonzero_exit"
    elif value.get("assertions", {}).get("status") == "failed":
        outcome = "assertion_failed"
    else:
        outcome = "unverified"
    return {**fields, "command_outcome": outcome}
