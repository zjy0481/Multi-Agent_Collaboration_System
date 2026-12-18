"""Bound the serialized message history while retaining complete tool exchanges."""
import json

from .model import ModelError


def size(messages):
    return len(json.dumps(messages, ensure_ascii=False))


def _exchanges(messages):
    groups = []
    for message in messages:
        if message.get("role") == "tool" and groups:
            groups[-1].append(message)
        else:
            groups.append([message])
    return groups


def collapse_repeated_reads(messages):
    """Keep the latest exact authorized body, without altering the durable receipts."""
    result = list(messages)
    reads, seen = set(), {}
    for i, message in enumerate(messages):
        if message.get("role") != "tool":
            reads = {call["id"] for call in message.get("tool_calls") or []
                     if call.get("function", {}).get("name") == "read_artifact"}
            continue
        if message.get("tool_call_id") not in reads or len(message["content"]) <= 600:
            continue
        try:
            receipt = json.loads(message["content"])
            item = receipt["result"]
            if not receipt.get("ok") or not isinstance(item["content"], str):
                continue
            key = (item["version_id"], json.dumps(item.get("text_range"), sort_keys=True), item["content"])
        except (TypeError, ValueError, KeyError):
            continue
        if key in seen:
            old = seen[key]
            short = {"version_id": key[0], "text_range": item.get("text_range"),
                     "hint": "Repeated body omitted. Consult the later read of this same version and range."}
            result[old] = {**messages[old], "content": json.dumps({"ok": True, "result": short})}
        seen[key] = i
    return result


def _compact_delivery(message, *, packet_budget=None):
    payload = json.loads(message["content"])
    keep = {key: payload[key]
            for key in ("message", "goal_id", "source_message", "fork_message", "next_goal_activation",
                        "assignment_guidance", "platform_guidance", "proposal_action", "goal_close_ready",
                        "work_purpose", "acceptance_needed", "promoted_from", "prior_clarifications", "recheck")
            if key in payload}
    keep["delivery"] = {key: value for key, value in payload["delivery"].items()
                        if key in ("purpose", "event_id", "session_id", "message_id")}
    if payload.get("answers"):
        keep["answer_message_ids"] = [answer["id"] for answer in payload["answers"]]
        keep["latest_answer"] = payload["answers"][-1]
    for key in ("dependency_outputs", "dependency_blockers", "dependency_guidance"):
        if key in payload:
            keep[key] = payload[key]
    for key in ("task", "proposal", "result_reference"):
        if key in payload:
            keep[key] = {k: v for k, v in payload[key].items() if k in
                         ("id", "revision", "submission_id", "review_id", "version", "status")}
    if request := payload.get("review_request"):
        submission = request["submission"]
        keep["review_request"] = {"submission": {
            **{key: submission[key] for key in ("id", "task_id", "task_revision")},
            "versions": [{"version_id": version["version_id"]} for version in submission.get("versions", [])],
        }}
        if "packet" in request and (packet_budget is None or size(request["packet"]) <= packet_budget):
            keep["review_request"]["packet"] = request["packet"]
    keep["history_note"] = "Retrieve the full authorized task/proposal or message by ID."
    return {"role": "user", "content": json.dumps(keep, ensure_ascii=False)}


def _compact_artifact_exchange(group):
    """Replace successful artifact bodies with clearly marked, exact short excerpts."""
    decision, *receipts = group
    if decision.get("role") != "assistant":
        return None
    calls = {call.get("id"): call for call in decision.get("tool_calls") or []}
    compact = [decision]
    changed = False
    for receipt in receipts:
        call = calls.get(receipt.get("tool_call_id"), {})
        if call.get("function", {}).get("name") != "read_artifact":
            compact.append(receipt)
            continue
        try:
            payload = json.loads(receipt["content"])
            result = payload["result"]
            content = result["content"]
            if payload.get("ok") is not True or not isinstance(content, str) or len(content) <= 600:
                raise ValueError
            if not isinstance(result.get("version_id"), str):
                raise ValueError
            text_range = result.get("text_range")
            if text_range is None:
                text_range = {"start_char": 0, "end_char": len(content), "total_chars": len(content)}
            start = text_range["start_char"]
            if (not isinstance(start, int) or isinstance(start, bool) or start < 0
                    or text_range["end_char"] != start + len(content)):
                raise ValueError
            excerpt = content[:600]
            record = {key: result[key] for key in ("version_id", "artifact_id", "version", "source_path", "path", "sha256")
                      if key in result}
            record.update({"text_range": text_range, "excerpt": excerpt,
                           "excerpt_range": {"start_char": start, "end_char": start + len(excerpt)},
                           "omitted_chars": len(content) - len(excerpt),
                           "hint": "Excerpt only; retrieve the authorized version and range for full evidence."})
            compact.append({**receipt, "content": json.dumps({"ok": True, "result": record}, ensure_ascii=False)})
            changed = True
        except (KeyError, TypeError, ValueError):
            compact.append(receipt)
    return compact if changed else None


def _short_receipt(content):
    """Keep structured verification facts ahead of noisy process output."""
    if len(content) <= 1500:
        return content
    try:
        result = json.loads(content)["result"]
    except (TypeError, ValueError, KeyError):
        result = None
    if isinstance(result, dict) and result.get("verification_receipt_id"):
        record = {k: result[k] for k in (
            "verification_receipt_id", "passed", "execution_status", "exit_code", "timed_out",
            "inputs_unchanged", "command_sha256", "package_verified", "mode"
        ) if k in result}
        assertions = result.get("assertions", {})
        record["assertions"] = {k: assertions[k] for k in ("status", "total", "passed", "failed") if k in assertions}
        checks = assertions.get("assertions", [])
        record["failed_ids"] = [a["id"][:64] for a in checks if a.get("passed") is False][:4]
        inputs = result.get("inputs", [])
        record["inputs"] = [{"version_id": i["version_id"]} for i in inputs[:6]]
        record["input_count"] = len(inputs)
        if result.get("package"):
            record["package_version_id"] = result["package"]["version_id"]
        record["logs_omitted"] = True
        return json.dumps({"ok": True, "result": record}, ensure_ascii=False)
    return json.dumps({"excerpt": content[:1200], "omitted_chars": len(content) - 1200,
                       "hint": "Full result retained in turn receipts; retrieve the object by ID."})


def bounded_messages(system, history, current, budget, state):
    """History is expendable. Current input, tool pairs and later nudges stay in causal order."""
    full = [system, *history, *current]
    if state is None and size(full) <= budget:
        return full
    first = current[0]
    if size([system, first]) > budget // 2:
        first = _compact_delivery(first, packet_budget=budget // 6)
    prefix = [system]
    if state:
        prefix.append({"role": "user", "content": json.dumps(state, ensure_ascii=False)})
    prefix.append(first)
    if size(prefix) > budget:
        raise ModelError("Current delivery and required context exceed the model input budget; use a smaller delivery")
    # Keep whole recent prior turns and atomic assistant/tool exchanges. Never edit the audit journal.
    prior_turns = []
    for message in history:
        if message["role"] == "user" or not prior_turns:
            prior_turns.append([])
        prior_turns[-1].append(message)
    recent = {}
    remaining = budget - size(prefix)
    groups = _exchanges(current[1:])
    mandatory = {i for i, group in enumerate(groups) if group[0]["role"] == "user"}
    latest_decision = next((i for i in reversed(range(len(groups))) if groups[i][0]["role"] == "assistant"), None)
    if latest_decision is not None:
        mandatory.add(latest_decision)
    # Reserve the current steering and latest decision before taking older evidence.
    order = sorted(mandatory, key=lambda i: groups[i][0]["role"] != "user")
    order.extend(i for i in reversed(range(len(groups))) if i not in mandatory)
    for i in order:
        group = groups[i]
        cost = size(group)
        if cost > remaining and len(group) > 1 and i not in mandatory:
            compact = _compact_artifact_exchange(group)
            if compact is not None and size(compact) < cost:
                group, cost = compact, size(compact)
        if cost > remaining and len(group) > 1 and i in mandatory:
            decision, *receipts = group
            compact = [decision]
            for receipt in receipts:
                content = _short_receipt(receipt['content'])
                compact.append({**receipt, "content": content})
            if size(compact) > remaining:
                # Preserve call IDs, names and pairing, replacing only oversized historical arguments.
                calls = []
                for call in decision["tool_calls"]:
                    function = call["function"]
                    if len(function["arguments"]) > 512:
                        function = {**function, "arguments": json.dumps({"archived_arguments": True})}
                    calls.append({**call, "function": function})
                compact[0] = {**decision, "tool_calls": calls}
            group, cost = compact, size(compact)
        if cost > remaining:
            if i in mandatory:
                raise ModelError("Current steering and latest tool exchange exceed the model input budget")
            continue
        recent[i] = group
        remaining -= cost
    prior = []
    for group in reversed(prior_turns):
        cost = size(group)
        if cost > remaining:
            break
        prior.append(group)
        remaining -= cost
    return [system, *(m for group in reversed(prior) for m in group), *prefix[1:],
            *(m for i in sorted(recent) for m in recent[i])]


def fit_delivery(system, history, current, budget, state, *, refocus, trimmed):
    """Try a smaller input after consecutive failures, preserving mandatory messages."""
    if refocus:
        try:
            return bounded_messages(system, history, current, budget // 2, state), budget // 2
        except ModelError:
            # A long human supplement or review may require the normal budget.
            # A recovery optimization must not make a valid request unsendable.
            full = [system, *history, *current]
            if not trimmed and size(full) <= budget:
                return full, budget
    return bounded_messages(system, history, current, budget, state), budget
