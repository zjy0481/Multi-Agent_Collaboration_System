"""Addressed updates for the next decision of an existing formal action."""

from .journal import WORK_TURNS
from .teams import TeamNotFound


def work_updates(chat, actor, turn_id):
    """Project from durable deliveries, including messages sent between retries.

    An action may span multiple turns. A reply must refer to its own notice or
    send receipt. Unthreaded coordination requires an explicit group goal and
    recipient. Private chat and prior tasks do not become a general inbox.
    """
    rows = chat.db.execute(f"""
        WITH work(turn_id) AS ({WORK_TURNS}),
        notices AS (
            SELECT d.event_id, d.message_id FROM work w
            JOIN scheduled_turns s USING(turn_id)
            JOIN message_deliveries d USING(event_id,session_id,purpose)
            WHERE d.session_id=:role
        ), anchors AS (
            SELECT message_id FROM notices
            UNION SELECT json_extract(r.result,'$.result.message_id') FROM work w
            JOIN execution_receipts r USING(turn_id)
            WHERE r.name='send_message' AND r.state='completed' AND json_extract(r.result,'$.ok')=1
        )
        SELECT m.id,m.seq,count(*) OVER () AS total,
               row_number() OVER (
                    PARTITION BY CASE WHEN m.kind IN ('chat','progress') THEN 'coordination' ELSE m.kind END
                    ORDER BY m.seq DESC) AS position
        FROM work_recovery r
        JOIN team_goals g ON g.source_message_id=r.source_id AND g.team_id=:team AND g.status='active'
        JOIN team_messages m ON m.team_id=g.team_id AND m.seq>(SELECT min(event_id) FROM notices)
        JOIN message_deliveries d ON d.message_id=m.id AND d.session_id=r.session_id
        LEFT JOIN message_goal_scopes s ON s.message_id=m.id
        WHERE r.turn_id=:turn AND r.session_id=:role AND r.action_key IS NOT NULL
          AND d.purpose IN ('message','message.correction')
          AND (s.goal_id IS NULL OR s.goal_id=g.id)
          AND (
            (m.kind='correction' AND m.reply_to IN anchors)
            OR (m.kind='supplement' AND m.reply_to=g.source_message_id AND m.recipient_id IS NULL
                AND NOT EXISTS (SELECT 1 FROM supplement_inputs i WHERE i.message_id=m.id
                                AND i.session_id=:role AND i.status IN ('queued','applied')))
            OR (m.kind IN ('chat','progress') AND m.recipient_id IS NULL
                AND ((m.reply_to IS NULL AND s.goal_id=g.id) OR m.reply_to IN anchors))
          )
        ORDER BY (position=1) DESC, m.seq DESC LIMIT 6
    """, {"turn": turn_id, "team": actor.team_id, "role": actor.session_id}).fetchall()
    # Reserve one place per kind, then fill by recency. Present in timeline order.
    updates = []
    for row in sorted(rows, key=lambda r: r["seq"]):
        try:
            message = chat.get_message(actor.team_id, actor, row["id"])
        except TeamNotFound:
            continue
        item = {k: message[k] for k in ("id", "sender_id", "kind", "reply_to")}
        item["text"] = message["text"][:600]
        if len(message["text"]) > 600:
            item["truncated"] = True
        if message["recipient_id"]:
            item["private"] = True
        updates.append(item)
    if not updates:
        return {}
    view = {"work_updates": updates}
    if rows[0]["total"] > len(rows):
        view["work_updates_omitted"] = rows[0]["total"] - len(rows)
    return view
