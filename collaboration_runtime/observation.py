"""An operator's read-only projection, separate from message and artifact readers."""

import json
import re
from typing import Literal

from pydantic import Field

from .collaboration import Command
from .teams import TeamConflict


class ObservationInput(Command):
    mode: Literal["off", "future", "all"]
    expected_revision: int = Field(ge=0, strict=True)


EVENT_TYPES = (
    "proposal.created", "proposal.countered", "proposal.confirmed", "proposal.rejected",
    "proposal.withdrawn", "task.assigned", "task.updated", "task.submitted", "task.approved",
    "task.returned", "task.ready", "task.needs_recheck",
)

# Never project raw event payloads, references, tool outputs or credential fields.
# LocalAuth issues 32 random bytes encoded as 43 URL-safe characters. Mask even
# rotated credentials, which are no longer in the digest table.
_MASK = "[凭据已隐藏]"
_UNSAFE = re.compile(r"(?ai)-----BEGIN [^-\n]*PRIVATE KEY-----|\b[a-z][a-z0-9+.-]{0,20}://[^/\s]+@")
_CREDENTIAL = re.compile(
    r"(?ai)(?:bearer|basic)\s+\S+|(?:sk-|gh[pousr]_|github_pat_)[a-z0-9_-]{12,}"
    r"|\b[\w-]*(?:api[_-]?key|password|token|secret|cookie)[\"']?\s*[:=：]\s*"
    r"""(?:"[^"\n]*"|'[^'\n]*'|[^\s,;，；]+)"""
    r"|[a-z0-9_-]{43,}"
)


def message_filter(operator_token, host_token):
    """Bind exact credentials to one authenticated request, never to the stored service."""
    credentials = sorted(filter(None, (operator_token, host_token)), key=len, reverse=True)

    def display(text):
        if _UNSAFE.search(text):
            return _MASK
        # Custom tokens accept punctuation and can be embedded without word boundaries.
        for credential in credentials:
            text = text.replace(credential, _MASK)
        return _CREDENTIAL.sub(_MASK, text)

    return display


def _decision(row):
    event = row["type"]
    record = json.loads(row["data"])
    terms = record["terms"]
    owner, reviewer = terms["owner_id"], terms["reviewer_id"]
    proposal = event.startswith("proposal.")
    if event == "proposal.confirmed":
        # Each confirmation is emitted just before saving the new receipt.
        added = set(record["confirmation_ids"]) - set(record["confirmation_events"])
        actor = next(iter(added)) if len(added) == 1 else None
    elif event in {"proposal.rejected", "proposal.withdrawn"}:
        actor = record["closed_by"]
    elif proposal:
        actor = record["proposer_id"]
    elif event in {"task.assigned", "task.updated"}:
        actor = record["registrar_id"]
    elif event == "task.submitted":
        actor = owner
    elif event in {"task.approved", "task.returned"}:
        actor = reviewer
    else:
        actor = None  # Automatic dependency notifications have no speaker.
    # Older databases have no event timestamp. Do not date a review by task creation.
    created_at = row["occurred_at"]
    if not created_at:
        if event in {"proposal.created", "proposal.countered", "task.assigned", "task.updated"}:
            created_at = record["created_at"]
        else:
            created_at = record.get("closed_at") or row["notification_time"]
    return {
        "seq": row["seq"], "type": event, "created_at": created_at, "actor_id": actor,
        "owner_id": owner, "reviewer_id": reviewer, "dispatcher_id": record["dispatcher_id"],
        "goal_id": record["goal_id"], "task_id": record["task_id"] if proposal else record["id"],
        "proposal_id": record["id"] if proposal else record["proposal_id"],
        "version": record["version"] if proposal else record["revision"],
    }


class ObservationService:
    def __init__(self, collaboration):
        self.chat = collaboration
        self.db = collaboration.db

    def settings(self, team_id):
        row = self.db.execute("SELECT mode, after_seq, revision FROM team_observation WHERE team_id=?",
                              (team_id,)).fetchone()
        return dict(row) if row else {"mode": "off", "after_seq": 0, "revision": 0}

    def configure(self, team_id, body):
        self.chat.teams.get(team_id)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.settings(team_id)
            if current["revision"] != body.expected_revision:
                raise TeamConflict("Observation settings have changed")
            if current["mode"] != body.mode:
                after = self.chat._head(team_id) if body.mode == "future" else 0
                self.db.execute("""
                    INSERT INTO team_observation VALUES (?, ?, ?, ?)
                    ON CONFLICT(team_id) DO UPDATE SET mode=excluded.mode,
                        after_seq=excluded.after_seq, revision=excluded.revision
                """, (team_id, body.mode, after, current["revision"] + 1))
            return self.settings(team_id)

    @staticmethod
    def scope(settings):
        return f":observation:{settings['revision']}"

    def snapshot(self, team_id, actor, before, limit, *, display):
        self.chat.teams.get(team_id)
        with self.db:
            self.db.execute("BEGIN")
            settings = self.settings(team_id)
            head = self.chat._head(team_id)
            cursor = self.chat.cursor(team_id, actor, head, scope=self.scope(settings))
            items = self.read(team_id, settings, 0, limit + 1, display=display, before=before or head + 1)
        return {"mode": settings["mode"], "revision": settings["revision"], "cursor": cursor,
                "items": items[-limit:], "before": items[-limit]["seq"] if len(items) > limit else None}

    def _thread_scopes(self, team_id, ids, floor):
        """Resolve explicit ancestry in one batch, even when a parent is outside this page."""
        if not ids:
            return {}
        rows = self.db.execute(f"""
            WITH RECURSIVE thread(item, id, parent, seq) AS (
                SELECT id, id, reply_to, seq FROM team_messages
                WHERE team_id=? AND id IN ({','.join('?' for _ in ids)})
                UNION ALL
                SELECT t.item, p.id, p.reply_to, p.seq FROM thread t JOIN team_messages p
                  ON p.id=t.parent AND p.team_id=? AND p.seq<t.seq AND p.seq>?
            )
            SELECT t.item, COALESCE(s.goal_id, g.id, q.goal_id, json_extract(d.data, '$.goal_id')) AS goal,
                   CASE WHEN e.type LIKE 'task.%' THEN json_extract(d.data, '$.id')
                        ELSE json_extract(d.data, '$.task_id') END AS task, a.id AS assignment
            FROM thread t
            LEFT JOIN message_goal_scopes s ON s.message_id=t.id
            LEFT JOIN team_goals g ON g.source_message_id=t.id
            LEFT JOIN team_messages a ON a.id=t.id AND a.kind='assignment' AND a.recipient_id IS NULL
            LEFT JOIN human_questions q ON q.question_id=t.id
            LEFT JOIN delegation_notifications n ON n.message_id=t.id
            LEFT JOIN collaboration_events e ON e.seq=n.event_id AND e.team_id=? AND e.seq>?
            LEFT JOIN delegation_events d ON d.seq=e.seq
                AND (e.type NOT IN ('proposal.created','proposal.countered')
                     OR json_extract(d.data, '$.assistant_session_id') IS NULL)
            ORDER BY t.seq DESC
        """, (team_id, *ids, team_id, floor, team_id, floor))
        scopes = {}
        for item, goal, task, assignment in rows:
            if goal:
                scope = scopes.setdefault(item, {"goal_id": goal})
                if task and scope["goal_id"] == goal:
                    scope.setdefault("task_id", task)
            elif assignment:
                # The ordinary group stream may register the goal after the observed reply.
                scopes.setdefault(item, {"goal_id": None, "assignment_id": assignment})
        return scopes

    def read(self, team_id, settings, after, limit, *, display, before=None):
        if settings["mode"] == "off":
            return []
        # A direct conversation needs two distinct, formal members of THIS team.
        # Skip automated deliveries even when a notification used a member as sender.
        order = "DESC" if before is not None else "ASC"
        floor = settings["after_seq"]
        rows = self.db.execute(f"""
            WITH roster AS (
                SELECT json_extract(details, '$.member_id') AS id FROM members WHERE team_id=?
            )
            SELECT e.seq, e.type, m.id, m.sender_id, m.recipient_id, m.kind, m.text, m.created_at,
                   parent.id AS reply_to, d.data, d.occurred_at,
                   CASE WHEN d.data IS NOT NULL AND d.occurred_at IS NULL THEN
                       (SELECT MIN(nm.created_at) FROM delegation_notifications n
                        JOIN team_messages nm ON n.message_id=nm.id WHERE n.event_id=e.seq)
                   END AS notification_time
            FROM collaboration_events e
            LEFT JOIN team_messages m ON m.seq=e.seq AND m.team_id=e.team_id
            LEFT JOIN team_messages parent ON parent.id=m.reply_to AND parent.team_id=e.team_id
                AND parent.seq>? AND parent.recipient_id IS NOT NULL
                AND parent.id NOT IN (SELECT message_id FROM delegation_notifications)
            LEFT JOIN delegation_events d ON d.seq=e.seq
            WHERE e.team_id=? AND e.seq>? AND e.seq<? AND (
                (e.type='message.created' AND m.kind IN ('chat','progress','correction')
                 AND m.sender_id<>m.recipient_id AND m.sender_id IN (SELECT id FROM roster)
                 AND m.recipient_id IN (SELECT id FROM roster)
                 AND NOT EXISTS (SELECT 1 FROM delegation_notifications WHERE message_id=m.id)
                 AND NOT EXISTS (SELECT 1 FROM fork_messages WHERE message_id=m.id)
                 AND NOT EXISTS (SELECT 1 FROM message_deliveries WHERE event_id=e.seq AND purpose='goal.terminal'))
                OR (d.data IS NOT NULL AND e.type IN ({','.join('?' for _ in EVENT_TYPES)})
                    AND (e.type NOT IN ('proposal.created','proposal.countered')
                         OR json_extract(d.data, '$.assistant_session_id') IS NULL))
            ) ORDER BY e.seq {order} LIMIT ?
        """, (team_id, floor, team_id, max(floor, after), before or 2**63 - 1, *EVENT_TYPES, limit)).fetchall()
        scopes = self._thread_scopes(team_id, [row["id"] for row in rows if row["id"]], floor)
        items = []
        for row in rows:
            if row["type"] == "message.created":
                item = {k: row[k] for k in ("seq", "type", "id", "kind", "sender_id", "recipient_id",
                                             "created_at", "reply_to")}
                item.update(scopes.get(row["id"], {"goal_id": None}))
                item["text"] = display(row["text"])
                items.append(item)
            else:
                items.append(_decision(row))
        return items[::-1] if before is not None else items
