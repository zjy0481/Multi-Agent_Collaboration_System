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


def _compact_delivery(message, *, packet_budget=None):
    payload = json.loads(message["content"])
    keep = {key: payload[key]
            for key in ("message", "goal_id", "source_message", "fork_message", "next_goal_activation",
                        "assignment_guidance", "platform_guidance", "proposal_action", "goal_close_ready")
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
                content = receipt["content"]
                if len(content) > 1500:
                    content = json.dumps({"excerpt": content[:1200], "omitted_chars": len(content) - 1200,
                                          "hint": "Full result retained in turn receipts; retrieve the object by ID."})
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
