"""Permission-filtered timings from durable execution events."""
from collections import Counter
from datetime import datetime
import json
import math

from .collaboration import READABLE_MESSAGE
from .local_auth import OPERATOR_ID
from .telemetry import safe_stream_metrics


INPUT_FIELDS = ("message_chars", "tool_chars", "tools", "available_tools", "max_calls",
                "estimated_input_tokens", "tool_tokens")
WINDOW_FIELDS = ("context_window_tokens", "output_reserve_tokens", "input_limit_tokens")
USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens")
VALIDATION_TOOLS = {"run_validation", "verify_package"}


def _measurement(value):
    return type(value) in (int, float) and 0 <= value < 2**63 and math.isfinite(value)


def _measurements(data, fields):
    return {key: data[key] for key in fields if _measurement(data.get(key))}


def _observed(rows, field):
    return [row[field] for row in rows if _measurement(row.get(field))]


def _sum_observed(rows, field):
    values = _observed(rows, field)
    return sum(values) if values else None


def _seconds(milliseconds):
    return sum(milliseconds) / 1000 if milliseconds else None


def _usage(data):
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return {}
    return {key: usage[key] for key in USAGE_FIELDS
            if type(usage.get(key)) is int and 0 <= usage[key] < 2**63}


def _context_adjustment(payload):
    item = _measurements(payload, ("step", "generation", "chars", "before_chars", "after_chars", "tool_chars",
                                   "budget_chars", "work_context_tokens", "before_tokens", "after_tokens"))
    if "before_chars" in item and "after_chars" in item:
        item["reduced"] = item["after_chars"] < item["before_chars"]
    elif type(payload.get("reduced")) is bool:
        item["reduced"] = payload["reduced"]
    if type(payload.get("fallback")) is bool:
        item["fallback"] = payload["fallback"]
    if payload.get("fallback_reason") == "half_budget_unavailable":
        item["fallback_reason"] = payload["fallback_reason"]
    if payload.get("reason") in ("consecutive_failures", "context_limit", "retained_window", "provider_overflow"):
        item["reason"] = payload["reason"]
    if payload.get("strategy") in ("prune", "archive", "checkpoint", "history", "refocus"):
        item["strategy"] = payload["strategy"]
    if payload.get("summary") in ("used", "discarded", "unavailable"):
        item["summary"] = payload["summary"]
    return item


class _HarnessMetrics:
    """Count only events selected by the report's delivery ACL and time cutoff."""

    def __init__(self, accepted, assigned_at):
        self.accepted = set(accepted)
        self.assigned_at = assigned_at
        self.first = {}
        self.active_ms = Counter()
        self.longest_active_ms = None
        self.by_task = {}
        self.other_tokens = []
        self.counts = Counter()
        self.reads = set()
        self.waiting = {}
        self.environment_waiting = {}
        self.environment_durations = []
        self.automatic = set()
        self.recovered = set()
        self.interventions = set()
        self.wait_seconds = 0.0

    def record(self, row, event, data, when):
        turn = row["turn_id"]
        task_id = row["task_id"]
        if key := row["work_key"]:
            # Sum active decision and tool time, not operator waits, backoff, or time in the queue.
            if event in ("model.timing", "tool.timing") and _measurement(data.get("duration_ms")):
                self.active_ms[key] += data["duration_ms"]
                self.longest_active_ms = max(self.longest_active_ms or 0, self.active_ms[key])
            if event == "work.progress":
                self.active_ms[key] = 0
            if event == "tool.timing" and data.get("workspace_changed") is True:
                self.first["write"] = min(when, self.first.get("write", when))
            if event == "work.progress" and data.get("kind") in ("verified", "checked_change", "finding"):
                self.first["check"] = min(when, self.first.get("check", when))
        if event in ("model.timing", "model.attempt"):
            tokens = _usage(data).get("total_tokens")
            if task_id in self.accepted:
                stats = self.by_task.setdefault(task_id, Counter())
                if event == "model.timing":
                    if data.get("profile") != "compaction":
                        stats["model_decisions"] += 1
                else:
                    stats["model_attempts"] += 1
                    if tokens is not None:
                        stats["reported_token_attempts"] += 1
                        stats["total_reported_tokens"] += tokens
            elif event == "model.attempt" and tokens is not None:
                self.other_tokens.append(tokens)
        if event == "work.transition":
            if data.get("reason") == "checkpoint":
                self.counts["extensions"] += 1
            elif data.get("reason") == "nudged":
                self.counts["automatic_nudges"] += 1
            if data.get("state") == "retrying":
                self.waiting.setdefault(turn, when)
            elif began := self.waiting.pop(turn, None):
                self.wait_seconds += max(0, (when - began).total_seconds())
            if data.get("state") == "waiting_environment":
                if turn not in self.environment_waiting:
                    self.environment_waiting[turn] = when
                    self.counts["environment_waits"] += 1
            elif began := self.environment_waiting.pop(turn, None):
                self.environment_durations.append(max(0, (when - began).total_seconds()))
            if (turn in self.automatic and turn not in self.interventions
                    and data.get("state") == "finished" and data.get("reason") == "finished"):
                self.recovered.add(turn)
        elif event == "environment.requested":
            self.counts["environment_help"] += 1
        elif event == "model.retry_requested":
            source = data.get("source")
            if source == "recovery":
                self.automatic.add(turn)
                self.counts["recoveries"] += 1
            elif source in {"automatic", "automatic_displaced"}:
                self.counts["extensions"] += 1
            elif source == "operator":
                self.interventions.add(turn)
                self.counts["manual"] += 1
        elif event == "work.effect_reused":
            self.counts["reused"] += 1
        elif event == "tool.timing":
            if key := data.get("read_fingerprint"):
                self.reads.add((row["session_id"], key))
                self.counts["reads"] += 1
            if data.get("rejection_status") in (403, 404):
                self.counts["denials"] += 1
            if data.get("rejection_status") == 409 and data.get("name") in {"submit_result", "submit_with_evidence"}:
                self.counts["conflicts"] += 1

    def end_turn_projection(self, turn, cutoff):
        # Repeated checks during an outage do not restart its clock. An open
        # interval can be measured to a frozen report boundary, but an active
        # report has no durable end time for it.
        if turn in self.environment_waiting and cutoff is not None:
            self.environment_durations.append(max(0, (cutoff - self.environment_waiting[turn]).total_seconds()))

    def summary(self, models, attempts, tools, inputs, adjustments):
        counts = self.counts
        reads = counts["reads"]
        repeated = reads - len(self.reads)
        usages = [attempt.get("usage", {}) for attempt in attempts]
        reported = _observed(usages, "total_tokens")
        accepted_tokens = _observed(self.by_task.values(), "total_reported_tokens")
        request_wait = _observed(attempts, "request_wait_ms")
        response_handling = _observed(attempts, "response_handling_ms")
        streams = [a for a in attempts if a.get("streamed")]
        milestones = {key: round(max(0, (value - self.assigned_at).total_seconds()), 3)
                      for key, value in self.first.items()}
        input_sizes = {}
        for field in INPUT_FIELDS:
            values = _observed(inputs, field)
            input_sizes[field] = {"observations": len(values), "total": sum(values) if values else None,
                                  "max": max(values) if values else None}
        validation_modes = Counter(t.get("validation_mode", "unknown") for t in tools
                                   if t["name"] in VALIDATION_TOOLS)
        return {
            "model_decisions": len(models), "model_attempts": len(attempts),
            "streamed_attempts": len(streams),
            "stream_failures": dict(Counter(a.get("stream_failure") or a.get("timeout_phase") or a["outcome"]
                                            for a in streams if a["outcome"] != "success")),
            "time_to_first_write_seconds": milestones.get("write"),
            "time_to_first_check_seconds": milestones.get("check"),
            "longest_active_without_progress_seconds": (
                round(self.longest_active_ms / 1000, 3) if self.longest_active_ms is not None else None),
            "interrupted_streams": sum(a["outcome"] in ("stream_error", "timeout", "decision_timeout") for a in streams),
            "repetitive_streams": sum(bool(a.get("repetitive")) for a in streams),
            "high_reasoning_attempts": sum(t >= 32768 for t in _observed(usages, "reasoning_tokens")),
            "longest_silence_ms": max(_observed(streams, "max_silence_ms"), default=None),
            "longest_first_output_ms": max(_observed(streams, "first_output_ms"), default=None),
            "model_input_observations": len(inputs), "model_input_sizes": input_sizes,
            "request_wait_seconds": _seconds(request_wait), "request_wait_attempts": len(request_wait),
            "response_handling_seconds": _seconds(response_handling),
            "response_handling_attempts": len(response_handling),
            "accepted_task_usage": [
                {"task_id": task, "model_decisions": stats["model_decisions"],
                 "model_attempts": stats["model_attempts"], "reported_token_attempts": stats["reported_token_attempts"],
                 "total_reported_tokens": stats.get("total_reported_tokens")}
                for task, stats in self.by_task.items()
            ],
            "total_reported_tokens": sum(reported) if reported else None,
            "reported_token_attempts": len(reported),
            "reported_usage": {
                field: {"attempts": len(_observed(usages, field)), "total": _sum_observed(usages, field)}
                for field in USAGE_FIELDS
            },
            "accepted_task_reported_tokens": sum(accepted_tokens) if accepted_tokens else None,
            "accepted_task_reported_token_attempts": sum(s["reported_token_attempts"] for s in self.by_task.values()),
            "reported_tokens_outside_accepted_tasks": sum(self.other_tokens) if self.other_tokens else None,
            "outside_accepted_task_reported_token_attempts": len(self.other_tokens),
            "recovery_attempts": counts["recoveries"], "automatic_recovery_turns": len(self.automatic),
            "recovered_turns": len(self.recovered),
            "recovered_turn_ratio": len(self.recovered) / len(self.automatic) if self.automatic else None,
            "recovery_wait_seconds": round(self.wait_seconds, 3), "manual_retries": counts["manual"],
            "automatic_nudges": counts["automatic_nudges"],
            "checkpoint_extensions": counts["extensions"], "reused_effects": counts["reused"],
            "compacted_contexts": sum(a.get("reduced") is True for a in adjustments),
            "retained_contexts": sum(a.get("reduced") is False for a in adjustments),
            "unmeasured_context_adjustments": sum("reduced" not in a for a in adjustments),
            "context_fallbacks": sum(a.get("fallback") is True for a in adjustments),
            "context_fallback_observations": sum("fallback" in a for a in adjustments),
            "artifact_reads": reads,
            "repeated_artifact_reads": repeated, "repeated_read_ratio": repeated / reads if reads else None,
            "access_or_lookup_rejections": counts["denials"], "submission_conflicts": counts["conflicts"],
            "command_outcomes": dict(Counter(t["command_outcome"] for t in tools if t.get("command_outcome"))),
            "validation_modes": {mode: validation_modes[mode] for mode in ("probe", "test", "unknown")},
            "environment_help_requests": counts["environment_help"],
            "environment_waits": counts["environment_waits"],
            "environment_open_waits": len(self.environment_waiting),
            "environment_measured_waits": len(self.environment_durations),
            "environment_wait_seconds": (round(sum(self.environment_durations), 3)
                                         if self.environment_durations else None),
        }


def _message_metrics(db, team_id, actor, assignment_id, scope, end, terminal_event_id):
    """Count explicit message facts once, including requests that never ran."""
    messages = db.execute(f"""
        SELECT m.id, m.kind, m.sender_id, m.created_at,
            (EXISTS(SELECT 1 FROM message_deliveries d WHERE d.message_id=m.id AND d.purpose='task.replan')
             OR EXISTS(SELECT 1 FROM delegation_notifications n JOIN collaboration_events e ON e.seq=n.event_id
                       WHERE n.message_id=m.id AND e.type='task.replan')) AS replan,
            (SELECT c.question_id FROM clarification_corrections c WHERE c.message_id=m.id) AS clarification_question
        FROM team_messages m JOIN json_each(:messages) scoped ON scoped.value=m.id
        WHERE m.team_id=:team AND {READABLE_MESSAGE}
          AND (:terminal IS NULL OR m.seq < :terminal)
    """, {"messages": json.dumps(scope["message_ids"]), "team": team_id, "actor": actor.id,
          "terminal": terminal_event_id})
    readable = {m["id"]: m for m in messages if end is None or datetime.fromisoformat(m["created_at"]) <= end}
    questions = [q for q in scope["questions"] if q["question_id"] in readable]
    answers = {q["answer_message_id"] for q in questions if q["answer_message_id"] in readable}
    # Clarification corrections have their own durable relation, including
    # cases where the message itself used the ordinary chat kind.
    question_ids = {q["question_id"] for q in questions}
    corrections = {m["id"] for m in readable.values() if m["clarification_question"] in question_ids}
    nudges = {m["id"] for m in readable.values() if m["sender_id"] == OPERATOR_ID
              and m["kind"] == "nudge" and m["id"] not in answers | corrections}
    operator_inputs = [m for m in readable.values()
                       if m["sender_id"] == OPERATOR_ID and m["id"] not in answers | corrections | nudges]
    promotion = db.execute("SELECT source_id FROM assignment_promotions WHERE assignment_id=?",
                           (assignment_id,)).fetchone()
    return {
        "assignment_promotions": int(promotion is not None and promotion["source_id"] in readable),
        "operator_nudges": len(nudges),
        "operator_supplements": sum(m["kind"] == "supplement" for m in operator_inputs),
        "operator_corrections": sum(m["kind"] == "correction" for m in operator_inputs),
        "clarification_questions": len(questions), "clarification_answers": len(answers),
        "clarification_corrections": len(corrections),
    }, {m["id"] for m in readable.values() if m["replan"]}


def _issued_replans(db, turn, team_id, boundary, cutoff):
    # A durable handoff is a fact of its origin execution. A reader who can
    # inspect that delivery can count the issuance without reading the notice.
    return {row["id"] for row in db.execute("""
        SELECT m.id, m.created_at FROM work_handoffs h JOIN team_messages m ON m.id=h.notice_id
        WHERE h.turn_id=? AND m.team_id=? AND (? IS NULL OR m.seq < ?)
    """, (turn, team_id, boundary, boundary))
            if cutoff is None or datetime.fromisoformat(row["created_at"]) <= cutoff}


def _authorization_metrics(db, row, team_id, actor, boundary, cutoff):
    """The approval notice is detached from chat; bind it through its scheduled turn."""
    requests, results = set(), set()
    for notice in db.execute(f"""
        SELECT m.id, m.seq, m.created_at, reply.id AS result_id, reply.seq AS result_seq,
               reply.created_at AS result_created_at
        FROM git_actions a JOIN team_messages m ON m.id=a.notice_id
        LEFT JOIN team_messages reply ON reply.reply_to=m.id AND reply.team_id=m.team_id
          AND reply.kind='approval' AND reply.sender_id=:operator_id
          AND (reply.recipient_id IS NULL OR reply.sender_id=:actor OR reply.recipient_id=:actor)
        WHERE a.turn_id=:turn AND a.team_id=:team AND m.team_id=:team AND {READABLE_MESSAGE}
    """, {"turn": row["turn_id"], "team": team_id, "actor": actor.id, "operator_id": OPERATOR_ID}):
        if boundary is not None and notice["seq"] >= boundary:
            continue
        if cutoff is not None and datetime.fromisoformat(notice["created_at"]) > cutoff:
            continue
        requests.add(notice["id"])
        if (notice["result_id"] is not None and (boundary is None or notice["result_seq"] < boundary)
                and (cutoff is None or datetime.fromisoformat(notice["result_created_at"]) <= cutoff)):
            results.add(notice["result_id"])
    return len(requests), len(results)


def _team_usage(db, team_id, visible, *, through, frozen):
    """Operator-only team totals, without message, turn, role or per-attempt details."""
    if frozen and through is None:
        # Old reports lack a reliable execution boundary. Never include later work.
        return None
    totals = Counter()
    other = Counter()
    for seq, raw in db.execute("""SELECT e.seq,
            CASE WHEN json_type(e.payload,'$.usage')='object' THEN json_extract(e.payload,'$.usage') END
            FROM members m JOIN turns t ON t.role=m.session_id JOIN events e ON e.turn_id=t.id
            WHERE m.team_id=? AND e.type='model.attempt' AND (? IS NULL OR e.seq<=?)""",
            (team_id, through, through)):
        value = _usage({"usage": json.loads(raw) if raw else {}}).get("total_tokens")
        for counts in ((totals,) if seq in visible else (totals, other)):
            counts["model_attempts"] += 1
            if value is not None:
                counts["reported_token_attempts"] += 1
                counts["total_reported_tokens"] += value

    def summary(counts):
        return {"model_attempts": counts["model_attempts"],
                "reported_token_attempts": counts["reported_token_attempts"],
                "total_reported_tokens": counts.get("total_reported_tokens")}

    return {"scope": "team_member_turns_to_report_boundary",
            "all_member_turns": summary(totals), "outside_visible_deliveries": summary(other),
            "note": ("Cumulative member turns for this team. The difference includes other goals, unscoped "
                     "sessions and deliveries outside this report. Missing usage is unknown.")}


def project_latency(collaboration, team, actor, assignment, goal, ended_at, accepted_tasks=(), *, terminal_event_id=None):
    db = collaboration.db
    team_id = team["team_id"]
    goal_id = goal["id"] if goal is not None else None
    scope = collaboration.goal_lifecycle._scope_objects(
        team_id, goal_id, assignment["id"], report_event_id=terminal_event_id,
    )
    message_ids = scope["message_ids"]
    rows = db.execute(f"""
        SELECT s.turn_id, s.session_id, d.message_id, d.purpose, m.created_at, w.action_key AS work_key,
            CASE WHEN json_extract(w.action_key,'$[1]') IN ('owner','review','replan','recheck')
                 THEN json_extract(w.action_key,'$[2]') END AS task_id
        FROM scheduled_turns s JOIN message_deliveries d USING(event_id, session_id, purpose)
        LEFT JOIN work_recovery w ON w.turn_id=s.turn_id
        JOIN team_messages m ON m.id=d.message_id
        JOIN json_each(:messages) visible ON visible.value=m.id
        WHERE m.team_id=:team AND {READABLE_MESSAGE}
          AND (:terminal_event IS NULL OR m.seq < :terminal_event)
          AND (:operator OR s.session_id=:session)
        ORDER BY m.seq, s.rowid
    """, {"messages": json.dumps(message_ids), "team": team_id, "actor": actor.id,
          "operator": actor.is_operator, "session": actor.session_id,
          "terminal_event": terminal_event_id}).fetchall()
    queues, models, summaries, tools, attempts, inputs, adjustments = [], [], [], [], [], [], []
    visible_attempts = set()
    metrics = _HarnessMetrics(accepted_tasks, datetime.fromisoformat(assignment["created_at"]))
    members = {member["session_id"]: member["member_id"] for member in team["members"]}
    end = datetime.fromisoformat(ended_at) if ended_at else None
    message_metrics, replan_ids = _message_metrics(db, team_id, actor, assignment["id"], scope, end, terminal_event_id)
    authorization_requests = authorization_results = 0
    tables = {r["name"] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    # Chat sequence numbers and runtime log positions are independent. The
    # recorded boundary covers both late claims and late events of older turns.
    history = scope["history_until"]
    boundaries = set(history.values())
    if terminal_event_id is not None:
        boundaries.add(terminal_event_id)
    limits = {r["id"]: (r["last_execution_seq"], datetime.fromisoformat(r["created_at"]) if r["created_at"] else end)
              for r in db.execute("""
                  SELECT b.value AS id, l.last_execution_seq, m.created_at FROM json_each(?) b
                  LEFT JOIN report_execution_limits l ON l.collaboration_event_id=b.value
                  LEFT JOIN team_messages m ON m.seq=b.value
              """, (json.dumps(sorted(boundaries)),))}
    for row in rows:
        boundary = history.get(row["message_id"], terminal_event_id)
        through, cutoff = limits.get(boundary, (None, end))
        events = db.execute("""SELECT seq, type, CASE WHEN type!='turn.started' THEN payload END AS payload
                             FROM events WHERE turn_id=? AND (? IS NULL OR seq<=?)
                             AND type IN ('turn.started','turn.execution_started','model.timing','tool.timing',
                                          'model.attempt','work.transition','model.retry_requested','work.effect_reused',
                                          'model.context_compacted','model.context_retained','model.input',
                                          'environment.requested','work.progress') ORDER BY seq""",
                            (row["turn_id"], through, through)).fetchall()
        if through is not None and not events:
            continue
        first = next((json.loads(event["payload"]) for event in events
                      if event["type"] == "turn.execution_started"), None)
        # Older installations have no log boundary. In those reports require
        # evidence that execution actually started before the scope changed.
        if through is None and cutoff and (not first or not first.get("occurred_at")
                                           or datetime.fromisoformat(first["occurred_at"]) > cutoff):
            continue
        if "work_handoffs" in tables:
            replan_ids.update(_issued_replans(db, row["turn_id"], team_id, boundary, cutoff))
        if "git_actions" in tables:
            requests, results = _authorization_metrics(db, row, team_id, actor, boundary, cutoff)
            authorization_requests += requests
            authorization_results += results
        elapsed = None
        if first and first.get("occurred_at"):
            start = datetime.fromisoformat(first["occurred_at"])
            created = datetime.fromisoformat(row["created_at"])
            if start >= created and (cutoff is None or start <= cutoff):
                elapsed = (start-created).total_seconds()
        base = {"message_id": row["message_id"], "purpose": row["purpose"]}
        if row["session_id"] in members:
            base["member_id"] = members[row["session_id"]]
        if row["session_id"] == actor.session_id:
            base["turn_id"] = row["turn_id"]
        queues.append({**base, "seconds": elapsed})
        for event in events:
            if event["type"] in ("turn.started", "turn.execution_started"):
                continue
            payload = json.loads(event["payload"])
            if not payload.get("occurred_at"):
                continue  # Old retry events have no reliable time against a terminal cutoff.
            when = datetime.fromisoformat(payload["occurred_at"])
            if cutoff and when > cutoff:
                continue
            metrics.record(row, event["type"], payload, when)
            if event["type"] == "model.input":
                measured = _measurements(payload, ("step", "generation", *INPUT_FIELDS, *WINDOW_FIELDS))
                if type(payload.get("calibrated")) is bool:
                    measured["calibrated"] = payload["calibrated"]
                if payload.get("profile") == "compaction":
                    measured["profile"] = "compaction"
                inputs.append({**base, **measured})
                continue
            if event["type"] in ("model.context_compacted", "model.context_retained"):
                adjustments.append({**base, **_context_adjustment(payload)})
                continue
            if event["type"] not in ("model.timing", "tool.timing", "model.attempt"):
                continue
            elapsed_ms = payload.get("duration_ms")
            item = {**base, "seconds": elapsed_ms / 1000 if _measurement(elapsed_ms) else None,
                    "outcome": payload["outcome"]}
            if event["type"] == "model.attempt":
                item.update(safe_stream_metrics(payload))
                item.update(_measurements(payload, ("attempt", "http_status", "decision_timeout_ms",
                                                   "decision_remaining_ms", "retry_after_seconds",
                                                   "request_wait_ms", "response_handling_ms")))
                if "profile" in payload:
                    item["profile"] = payload["profile"]
                if "usage" in payload:
                    item["usage"] = _usage(payload)
                visible_attempts.add(event["seq"])
                attempts.append(item)
            elif event["type"] == "tool.timing":
                item["name"] = payload["name"]
                if item["name"] in ("run_command", *VALIDATION_TOOLS):
                    item["command_outcome"] = payload.get("command_outcome")
                    item.update(exit_code=payload.get("exit_code"), timed_out=payload.get("timed_out"))
                if item["name"] in VALIDATION_TOOLS and payload.get("validation_mode") in ("probe", "test"):
                    item["validation_mode"] = payload["validation_mode"]
                tools.append(item)
            elif payload.get("profile") == "compaction":
                summaries.append(item)
            else:
                models.append(item)
        metrics.end_turn_projection(row["turn_id"], cutoff)
    harness = metrics.summary(models, attempts, tools, inputs, adjustments)
    harness["summary_requests"] = len(summaries)
    harness.update(message_metrics, replan_requests=len(replan_ids), authorization_requests=authorization_requests,
                   authorization_result_notices=authorization_results)
    admin = {}
    if actor.is_operator:
        through = limits.get(terminal_event_id, (None, None))[0]
        admin["team_usage"] = _team_usage(db, team_id, visible_attempts, through=through, frozen=bool(end))
    return {**admin, "scope": "visible_deliveries", "queue": queues, "model_decisions": models, "tools": tools,
            "attempts": attempts, "model_inputs": inputs, "context_adjustments": adjustments,
            "harness": harness, "model_seconds": _sum_observed(models + summaries, "seconds"),
            "summary_requests": summaries,
            "tool_seconds": _sum_observed(tools, "seconds"),
            "note": ("Model and tool durations are summed across visible roles; concurrent intervals overlap. "
                     "Queue is message creation to first execution; recovery waits are not included. "
                     "Input token estimates include tool definitions. Character counts list tools separately. "
                     "Summaries are separate from decisions and included in model time, inputs and usage. "
                     "These are per-request estimates, not cumulative window usage. "
                     "Request wait includes the non-streaming response transfer; response handling measures local processing. "
                     "Usage totals include reported values only; accepted-task usage is attributed once per visible formal attempt. "
                     "Environment waits sum observed intervals, ending open intervals at a frozen boundary when available. "
                     "Message counts use readable scoped messages. Replans count distinct issued notices from readable messages or visible origin deliveries. "
                     "Authorization results count recorded outcome notices.")}
