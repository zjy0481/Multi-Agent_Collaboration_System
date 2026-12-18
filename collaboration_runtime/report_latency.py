"""Permission-filtered timings from durable execution events."""
from collections import Counter
import json
from datetime import datetime

from .collaboration import READABLE_MESSAGE


class _HarnessMetrics:
    """Count only events selected by the report's delivery ACL and time cutoff."""

    def __init__(self, accepted):
        self.accepted = set(accepted)
        self.by_task = {}
        self.counts = Counter()
        self.reads = set()
        self.waiting = {}
        self.automatic = set()
        self.recovered = set()
        self.interventions = set()
        self.wait_seconds = 0.0

    def record(self, row, event, data, when):
        turn = row["turn_id"]
        task_id = row["task_id"]
        if task_id in self.accepted and event in ("model.timing", "model.attempt"):
            stats = self.by_task.setdefault(task_id, Counter())
            if event == "model.timing":
                stats["model_decisions"] += 1
            else:
                stats["model_attempts"] += 1
                tokens = data.get("usage", {}).get("total_tokens")
                if tokens is not None:
                    stats["reported_token_attempts"] += 1
                    stats["total_reported_tokens"] += tokens
        if event == "work.transition":
            if data.get("state") == "retrying":
                self.waiting[turn] = when
            elif began := self.waiting.pop(turn, None):
                self.wait_seconds += max(0, (when - began).total_seconds())
            if (turn in self.automatic and turn not in self.interventions
                    and data.get("state") == "finished" and data.get("reason") == "finished"):
                self.recovered.add(turn)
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
        elif event == "model.context_compacted":
            self.counts["compacted"] += 1
        elif event == "tool.timing":
            if key := data.get("read_fingerprint"):
                self.reads.add((row["session_id"], key))
                self.counts["reads"] += 1
            if data.get("rejection_status") in (403, 404):
                self.counts["denials"] += 1
            if data.get("rejection_status") == 409 and data.get("name") in {"submit_result", "submit_with_evidence"}:
                self.counts["conflicts"] += 1

    def summary(self, models, attempts, tools):
        counts = self.counts
        reads = counts["reads"]
        repeated = reads - len(self.reads)
        reported = [r["usage"]["total_tokens"] for r in attempts if "total_tokens" in r.get("usage", {})]
        return {
            "model_decisions": len(models), "model_attempts": len(attempts),
            "accepted_task_usage": [
                {"task_id": task, "model_decisions": stats["model_decisions"],
                 "model_attempts": stats["model_attempts"], "reported_token_attempts": stats["reported_token_attempts"],
                 "total_reported_tokens": stats.get("total_reported_tokens")}
                for task, stats in self.by_task.items()
            ],
            "total_reported_tokens": sum(reported) if reported else None,
            "reported_token_attempts": len(reported),
            "recovery_attempts": counts["recoveries"], "automatic_recovery_turns": len(self.automatic),
            "recovered_turns": len(self.recovered),
            "recovered_turn_ratio": len(self.recovered) / len(self.automatic) if self.automatic else None,
            "recovery_wait_seconds": round(self.wait_seconds, 3), "manual_retries": counts["manual"],
            "checkpoint_extensions": counts["extensions"], "reused_effects": counts["reused"],
            "compacted_contexts": counts["compacted"], "artifact_reads": reads,
            "repeated_artifact_reads": repeated, "repeated_read_ratio": repeated / reads if reads else None,
            "access_or_lookup_rejections": counts["denials"], "submission_conflicts": counts["conflicts"],
            "command_outcomes": dict(Counter(t["command_outcome"] for t in tools if t.get("command_outcome"))),
        }


def project_latency(collaboration, team, actor, assignment, goal, ended_at, accepted_tasks=(), *, terminal_event_id=None):
    db = collaboration.db
    team_id = team["team_id"]
    goal_id = goal["id"] if goal is not None else None
    scope = collaboration.goal_lifecycle._scope_objects(
        team_id, goal_id, assignment["id"], report_event_id=terminal_event_id,
    )
    message_ids = scope["message_ids"]
    rows = db.execute(f"""
        SELECT s.turn_id, s.session_id, d.message_id, d.purpose, m.created_at,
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
    queues, models, tools, attempts = [], [], [], []
    metrics = _HarnessMetrics(accepted_tasks)
    members = {member["session_id"]: member["member_id"] for member in team["members"]}
    end = datetime.fromisoformat(ended_at) if ended_at else None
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
        events = db.execute("""SELECT type, CASE WHEN type!='turn.started' THEN payload END AS payload
                             FROM events WHERE turn_id=? AND (? IS NULL OR seq<=?)
                             AND type IN ('turn.started','turn.execution_started','model.timing','tool.timing',
                                          'model.attempt','work.transition','model.retry_requested','work.effect_reused',
                                          'model.context_compacted') ORDER BY seq""",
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
            if event["type"] not in ("model.timing", "tool.timing", "model.attempt"):
                continue
            elapsed_ms = payload.get("duration_ms")
            item = {**base, "seconds": elapsed_ms / 1000 if elapsed_ms is not None else None,
                    "outcome": payload["outcome"]}
            if event["type"] == "model.attempt":
                item.update({k: payload[k] for k in ("attempt", "http_status", "profile", "usage",
                                                    "decision_timeout_ms", "decision_remaining_ms", "retry_after_seconds") if k in payload})
                attempts.append(item)
            elif event["type"] == "tool.timing":
                item["name"] = payload["name"]
                if item["name"] in ("run_command", "run_validation", "verify_package"):
                    item["command_outcome"] = payload.get("command_outcome")
                    item.update(exit_code=payload.get("exit_code"), timed_out=payload.get("timed_out"))
                tools.append(item)
            else:
                models.append(item)
    return {"scope": "visible_deliveries", "queue": queues, "model_decisions": models, "tools": tools,
            "attempts": attempts, "harness": metrics.summary(models, attempts, tools),
            "model_seconds": sum(x["seconds"] for x in models) if models else None,
            "tool_seconds": sum(x["seconds"] for x in tools) if tools else None,
            "note": "Model and tool durations are summed across visible roles; concurrent intervals overlap. Queue is message creation to first execution; recovery waits are not included."}
