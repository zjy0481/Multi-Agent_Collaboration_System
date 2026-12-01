"""Permission-filtered timings from durable execution events."""
import json
from datetime import datetime

from .collaboration import READABLE_MESSAGE


def project_latency(collaboration, team, actor, assignment, goal, ended_at):
    db = collaboration.db
    team_id = team["team_id"]
    goal_id = goal["id"] if goal is not None else None
    scope = collaboration.goal_lifecycle._scope_objects(team_id, goal_id, assignment["id"])
    message_ids = scope["message_ids"]
    rows = db.execute(f"""
        SELECT s.turn_id, s.session_id, d.message_id, d.purpose, m.created_at
        FROM scheduled_turns s JOIN message_deliveries d USING(event_id, session_id, purpose)
        JOIN team_messages m ON m.id=d.message_id
        JOIN json_each(:messages) visible ON visible.value=m.id
        WHERE m.team_id=:team AND {READABLE_MESSAGE}
          AND (:operator OR s.session_id=:session)
        ORDER BY m.seq, s.rowid
    """, {"messages": json.dumps(message_ids), "team": team_id, "actor": actor.id,
          "operator": actor.is_operator, "session": actor.session_id}).fetchall()
    queues, models, tools = [], [], []
    members = {member["session_id"]: member["member_id"] for member in team["members"]}
    cutoff = datetime.fromisoformat(ended_at) if ended_at else None
    for row in rows:
        events = db.execute("""SELECT type,payload FROM events WHERE turn_id=?
                             AND type IN ('turn.execution_started','model.timing','tool.timing') ORDER BY seq""",
                            (row["turn_id"],)).fetchall()
        first = next((json.loads(event["payload"]) for event in events
                      if event["type"] == "turn.execution_started"), None)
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
            if event["type"] == "turn.execution_started":
                continue
            payload = json.loads(event["payload"])
            if cutoff and datetime.fromisoformat(payload["occurred_at"]) > cutoff:
                continue
            item = {**base, "seconds": payload["duration_ms"] / 1000, "outcome": payload["outcome"]}
            if event["type"] == "tool.timing":
                item["name"] = payload["name"]
                if item["name"] == "run_command":
                    item.update(exit_code=payload.get("exit_code"), timed_out=payload.get("timed_out"))
                tools.append(item)
            else:
                models.append(item)
    return {"scope": "visible_deliveries", "queue": queues, "model_decisions": models, "tools": tools,
            "model_seconds": sum(x["seconds"] for x in models) if models else None,
            "tool_seconds": sum(x["seconds"] for x in tools) if tools else None,
            "note": "Model and tool durations are summed across visible roles; concurrent intervals overlap. Queue is message creation to first execution; recovery waits are not included."}
