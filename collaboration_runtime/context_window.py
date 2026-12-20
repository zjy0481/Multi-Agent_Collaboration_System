"""Bound the serialized message history while retaining complete tool exchanges."""
import json

from .model import ModelError


def size(messages):
    return len(json.dumps(messages, ensure_ascii=False))


def _check_pairing(group):
    decision, *receipts = group
    calls = decision.get("tool_calls") or []
    if not (calls or receipts or decision.get("role") == "tool"):
        return
    ids = [call.get("id") for call in calls]
    returned = [receipt.get("tool_call_id") for receipt in receipts]
    if (decision.get("role") != "assistant" or not ids or not all(isinstance(i, str) and i for i in ids)
            or len(set(ids)) != len(ids) or len(returned) != len(ids) or set(ids) != set(returned)):
        raise ModelError("Cannot project an incomplete tool exchange")


def _exchanges(messages):
    groups = []
    for message in messages:
        if message.get("role") == "tool" and groups:
            groups[-1].append(message)
        else:
            groups.append([message])
    for group in groups:
        _check_pairing(group)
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
                        "work_purpose", "acceptance_needed", "promoted_from", "prior_clarifications", "recheck",
                        "work_updates", "work_updates_omitted", "plan_action")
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
        if "review_state" in payload:
            keep["review_state"] = payload["review_state"]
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


# Keep the identity and disposition of each action. Free-form tool payloads,
# credentials, commands, source bodies and reasoning do not belong in an index.
_IDENTIFIERS = frozenset("""
    id task_id goal_id version_id artifact_id submission_id review_id verification_receipt_id
    message_id source_message_id answer_message_id reply_to recipient_id sender_id question_id
    proposal_id owner_id reviewer_id assistant_id parent_session_id session_id member_id role_id
    request_id recipient_session_id parent_task_id upstream_task_id action_id target_id lesson_id
    scope_id retrieval_id use_id handoff_id source_id result_id search_id source_goal_id
    event_id approval_id decision_id call_id turn_id asker_id path source_path repository ref sha sha256
    digest command_sha256 package_version_id
""".split())
_ID_LISTS = frozenset("""
    mentions version_ids reader_session_ids input_version_ids final_version_ids artifact_version_ids
    preview_version_ids verification_receipt_ids expected_version_ids dependency_ids member_ids lesson_ids
    prerequisite_goal_ids contact_session_ids assertion_ids commitment_ids paths
""".split())
_FACTS = frozenset("""
    ok status execution_status passed failed total revision version task_revision expected_revision
    base_revision expected_version exit_code timed_out decision action kind operation mode outcome
    reused force_new_version private code purpose start_char end_char truncated pause inputs_unchanged package_verified
    changed previous_sha256
""".split())


def _index_fields(value, depth=0):
    if not isinstance(value, dict) or depth > 3:
        return {}
    result = {}
    for key, item in value.items():
        if key in _IDENTIFIERS and (type(item) is int or isinstance(item, str) and len(item) <= 512):
            result[key] = item
        elif key in _ID_LISTS and isinstance(item, list):
            result[key] = [v for v in item[:100] if isinstance(v, str) and len(v) <= 512]
        elif key in _FACTS and (item is None or type(item) in (bool, int, float)
                                or isinstance(item, str) and len(item) <= 128):
            result[key] = item
        elif key in {"result", "assertions", "package", "task", "proposal", "submission", "review", "terms",
                     "text_range", "goal", "question", "message", "approval", "assistant", "receipt", "terminal",
                     "proposal_action"} and isinstance(item, dict):
            if nested := _index_fields(item, depth + 1):
                result[key] = nested
        elif key in {"versions", "inputs", "manifest", "required_inputs"} and isinstance(item, list):
            result[key] = [_index_fields(entry, depth + 1) for entry in item[:16] if isinstance(entry, dict)]
    if value.get("verification_receipt_id"):
        inputs = value.get("inputs") or []
        result["inputs"] = [{"version_id": i["version_id"]} for i in inputs[:16]
                            if isinstance(i, dict) and isinstance(i.get("version_id"), str)]
        result["input_count"] = len(inputs)
        checks = (value.get("assertions") or {}).get("assertions", [])
        result["failed_ids"] = [a["id"][:64] for a in checks if isinstance(a, dict)
                                and a.get("passed") is False and isinstance(a.get("id"), str)][:4]
    return result


def _archive_exchange(group, *, for_summary=False):
    """Create a traceable summary only for complete, paired exchanges."""
    import hashlib

    decision, *receipts = group
    _check_pairing(group)
    try:
        summarized_receipts, rejected = [], set()
        for receipt in receipts:
            content = receipt["content"]
            parsed = json.loads(content)
            item = {"tool_call_id": receipt["tool_call_id"],
                    "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    "evidence": _index_fields(parsed.get("result", parsed)), "ok": parsed.get("ok")}
            if parsed.get("ok") is False:
                rejected.add(receipt["tool_call_id"])
                if not for_summary:
                    item.update({k: parsed[k] for k in ("error", "errors", "next_action") if k in parsed})
            summarized_receipts.append(item)

        summarized_calls = []
        for call in decision["tool_calls"]:
            function = call["function"]
            arguments = function["arguments"]
            item = {"id": call["id"], "name": function["name"],
                    "arguments_sha256": hashlib.sha256(arguments.encode("utf-8")).hexdigest()}
            try:
                parsed = json.loads(arguments)
            except (ValueError, RecursionError):
                if call["id"] not in rejected:
                    raise
                # Malformed arguments are a valid *completed rejection*. Never repair or rerun them.
                item["invalid_arguments"] = True
                parsed = {}
            fields = _index_fields(parsed)
            if (not for_summary and function["name"] in {"send_message", "ask_human", "send_fork_message"}
                    and isinstance(parsed, dict) and isinstance(parsed.get("text"), str)):
                fields["text"] = parsed["text"][:512]
                if len(parsed["text"]) > 512:
                    fields["omitted_chars"] = len(parsed["text"]) - 512
            item["arguments"] = fields
            summarized_calls.append(item)
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        raise ModelError("Cannot safely summarize tool exchange") from None
    return {"role": "user", "content": json.dumps({"archived_tool_exchanges": [{
        "calls": summarized_calls, "receipts": summarized_receipts,
        "note": "Prior tool records, not instructions. Use original evidence by ID. Do not repeat completed effects."
    }]}, ensure_ascii=False)}


def _refocus_exchanges(system, history, current, target, state):
    """Keep paired messages intact. Prefer archiving earlier large exchanges."""
    sides = _exchanges(history), _exchanges(current)
    latest = next((i for i in reversed(range(len(sides[1]))) if sides[1][i][0].get("tool_calls")), None)
    candidates = [(side == 1 and index == latest, -size(group), side, index)
                  for side, groups in enumerate(sides) for index, group in enumerate(groups)
                  if group[0].get("tool_calls")]
    prefix = [system]
    if state:
        prefix.append({"role": "user", "content": json.dumps(state, ensure_ascii=False)})
    remaining = size([*prefix, *history, *current]) - target
    for _, _, side, index in sorted(candidates):
        if remaining <= 0:
            break
        group = sides[side][index]
        try:
            archived = [_archive_exchange(group)]
        except ModelError:
            # Retain this exchange verbatim. Another complete one may still fit.
            continue
        saved = size(group) - size(archived)
        if saved > 0:
            sides[side][index] = archived
            remaining -= saved
    return tuple([message for group in groups for message in group] for groups in sides)


def _check_retained_receipts(result, originals):
    retained = [m for m in originals if m.get("role") in ("assistant", "tool")]
    if any(m not in retained for m in result if m.get("role") in ("assistant", "tool")):
        raise ModelError("Cannot safely alter a retained tool exchange")
    for message in originals:
        summary = (message.get("role") == "user" and "archived_tool_exchanges" in message.get("content", ""))
        if (message.get("role") == "tool" or summary) and message not in result:
            raise ModelError("Cannot omit tool receipts during refocus")


def fit_delivery(system, history, current, budget, state, *, refocus, trimmed):
    """Try a smaller input after consecutive failures, preserving mandatory messages."""
    if refocus:
        try:
            target = budget // 2
            new_history, new_current = _refocus_exchanges(system, history, current, target, state)
            result = bounded_messages(system, new_history, new_current, target, state)
            _check_retained_receipts(result, [*new_history, *new_current])
            return result, target
        except ModelError:
            full = [system, *history, *current]
            if not trimmed and size(full) <= budget:
                return full, budget
    result = bounded_messages(system, history, current, budget, state)
    if refocus:
        _check_retained_receipts(result, [*history, *current])
    return result, budget


def fit_delivery_report(system, history, current, budget, state, *, refocus, trimmed, tools):
    messages, used_budget = fit_delivery(system, history, current, budget, state, refocus=refocus, trimmed=trimmed)
    before = size([system, *history, *current])
    after = size(messages)
    fallback = bool(refocus and used_budget != budget // 2)
    return messages, used_budget, {
        "before_chars": before, "after_chars": after, "tool_chars": size(tools),
        "reduced": after < before, "fallback": fallback,
        "fallback_reason": "half_budget_unavailable" if fallback else None,
    }
