"""Persist only user-facing replies from an authenticated private chat delivery."""

import json
import re

from .local_auth import OPERATOR_ID
from .teams import TeamConflict
from .workflow import task_execution


_RECEIPT = "已收到你的消息。本次处理未能提供可公开的完整答复。"
_FAILED_RECEIPT = "已收到你的消息，但本次处理未能完成。"


class PrivateChatDelivery:
    def __init__(self, collaboration):
        self.chat = collaboration
        self.db = collaboration.db

    def is_user_chat(self, delivery, message, actor):
        purpose = delivery["purpose"]
        kinds = {"approval"} if purpose == "git.result" else {"chat", "nudge"}
        if (message["sender_id"] != OPERATOR_ID or message["recipient_id"] != actor.id
                or message["kind"] not in kinds or delivery["session_id"] != actor.session_id):
            return False
        if purpose == "message":
            return True
        if purpose not in {"clarification.resume", "clarification.correction", "git.result"}:
            return False
        origin = self.chat.original_delivery(delivery)
        if origin["purpose"] != "message" or origin["session_id"] != actor.session_id:
            return False
        source = self.chat.get_message(actor.team_id, actor, origin["message_id"])
        return (source["kind"] in {"chat", "nudge"} and source["sender_id"] == OPERATOR_ID
                and source["recipient_id"] == actor.id)

    def source_for_turn(self, turn_id):
        if turn_id is None:
            return None
        row = self.db.execute("""
            SELECT m.*, d.session_id, d.purpose, d.event_id, t.status AS turn_status, t.reply AS turn_reply
            FROM scheduled_turns s JOIN turns t ON t.id=s.turn_id AND t.role=s.session_id
            JOIN message_deliveries d USING(event_id,session_id,purpose)
            JOIN team_messages m ON m.id=d.message_id
            WHERE s.turn_id=?
        """, (turn_id,)).fetchone()
        if row is None:
            return None
        actor = self.chat.auth.member(row["session_id"])
        if actor is None or actor.team_id != row["team_id"]:
            return None
        delivery = {"message_id": row["id"], "event_id": row["event_id"],
                    "session_id": row["session_id"], "purpose": row["purpose"]}
        return (row, actor) if self.is_user_chat(delivery, row, actor) else None

    def visible_work(self, actor):
        """Only share live task metadata visible to this member and the operator."""
        service = self.chat.delegation
        if not service:
            return []
        result = []
        for row in self.db.execute("""SELECT t.id FROM delegation_tasks t
                JOIN team_goals g ON g.id=t.goal_id
                WHERE t.team_id=? AND g.status='active' ORDER BY t.rowid DESC""", (actor.team_id,)):
            task = service._task(actor.team_id, row["id"])
            if service._can_read(actor.team_id, actor, task):
                item = {"task_id": task["id"], "revision": task["revision"],
                        "owner_id": task["terms"]["owner_id"], "reviewer_id": task["terms"]["reviewer_id"],
                        "status": service.results.status(task)}
                if execution := task_execution(self.db, task):
                    item["execution"] = execution
                result.append(item)
                if len(result) >= 20:
                    break
        return result

    def prior_messages(self, message, actor):
        rows = self.db.execute("""
            SELECT * FROM team_messages WHERE team_id=? AND seq<?
            AND ((sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?))
            ORDER BY seq DESC LIMIT 12
        """, (actor.team_id, message["seq"], OPERATOR_ID, actor.id, actor.id, OPERATOR_ID))
        prior, remaining = [], 12_000
        for row in rows:
            if len(row["text"]) > remaining:
                break
            remaining -= len(row["text"])
            prior.append({"id": row["id"], "sender_id": row["sender_id"],
                          "kind": row["kind"], "text": row["text"]})
        return list(reversed(prior))

    def _safe_text(self, actor, text):
        # Reuse the platform credential filter while withholding exact private
        # content and role instructions from this newly public-to-user surface.
        from .observation import message_filter
        from .runtime import DELIVERY_PROMPT

        other_private = self.db.execute("""
            SELECT text FROM team_messages WHERE team_id=? AND recipient_id IS NOT NULL
            AND (sender_id=? OR recipient_id=?) AND sender_id<>? AND recipient_id<>?
        """, (actor.team_id, actor.id, actor.id, OPERATOR_ID, OPERATOR_ID))
        member = self.chat.teams.session(actor.session_id)
        protected = [row["text"] for row in other_private]
        protected.extend([member["prompt"], DELIVERY_PROMPT])
        for value in protected:
            value = value.strip()
            if not value:
                continue
            if text.strip() == value or (len(value) >= 8 and value in text):
                return _RECEIPT
            if len(value) >= 3 and re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", text):
                return _RECEIPT
            if len(value) >= 2 and not value.isascii() and value in text:
                return _RECEIPT
            if any(len(line.strip()) >= 40 and line.strip() in text for line in value.splitlines()):
                return _RECEIPT
        for candidate in set(re.findall(r"[\w.-]+", text)):
            if self.chat.auth.resolve(candidate) is not None:
                text = text.replace(candidate, "[凭据已隐藏]")
        return message_filter(None, None)(text).strip()[:12_000] or _RECEIPT

    def outgoing(self, turn_id, actor, recipient, text, reply_to, *, question=False):
        """Checked before insertion in the same write transaction as the reply receipt."""
        if recipient != OPERATOR_ID:
            return text, reply_to
        scoped = self.source_for_turn(turn_id)
        if scoped is None or actor != scoped[1]:
            return text, reply_to
        source = scoped[0]
        if self._existing(turn_id, source, actor):
            raise TeamConflict("A reply has already been sent for this message. Finish the turn.")
        safe = self._safe_text(actor, text)
        if question and safe == _RECEIPT:
            raise TeamConflict("Ask a specific question without including private messages or role instructions.")
        return safe, source["id"]

    def _remember(self, source, actor, reply_id, *, legacy_turn=None):
        # A different user message may have arrived before this reply. Sequence
        # order and the two participants do not establish which message it answered.
        if legacy_turn:
            # Older unthreaded messages can have identical request IDs and bodies.
            # The earliest successful send owns that post, even before migration.
            owner = self.db.execute("""
                SELECT r.turn_id FROM execution_receipts r JOIN turns t ON t.id=r.turn_id
                WHERE t.role=? AND r.name='send_message' AND r.state='completed'
                  AND json_extract(r.result,'$.ok')=1 AND json_extract(r.result,'$.result.message_id')=?
                ORDER BY r.rowid LIMIT 1
            """, (actor.session_id, reply_id)).fetchone()
            if owner and owner["turn_id"] != legacy_turn:
                return None
            if self.db.execute("""
                SELECT 1 FROM team_messages m JOIN events e ON e.turn_id=? AND e.type='turn.execution_started'
                WHERE m.id=? AND m.reply_to IS NULL AND json_extract(e.payload,'$.generation')=1
                  AND m.created_at < json_extract(e.payload,'$.occurred_at')
            """, (legacy_turn, reply_id)).fetchone():
                return None
        if not self.db.execute("""
            SELECT 1 FROM team_messages WHERE id=? AND team_id=? AND sender_id=?
                AND recipient_id=? AND seq>? AND (reply_to=? OR (? AND reply_to IS NULL))
                AND NOT EXISTS (SELECT 1 FROM private_chat_reply_receipts WHERE reply_id=? AND source_id!=?)
        """, (reply_id, actor.team_id, actor.id, OPERATOR_ID, source["seq"], source["id"],
              legacy_turn is not None, reply_id, source["id"])).fetchone():
            return None
        self.db.execute("INSERT OR IGNORE INTO private_chat_reply_receipts VALUES (?, ?)",
                        (source["id"], reply_id))
        return self.db.execute("SELECT reply_id FROM private_chat_reply_receipts WHERE source_id=?",
                               (source["id"],)).fetchone()[0]

    def record_explicit(self, turn_id, actor, reply_id):
        source = self.source_for_turn(turn_id)
        if source is not None and source[1] == actor:
            row = self.db.execute("SELECT recipient_id FROM team_messages WHERE id=?", (reply_id,)).fetchone()
            if row and row[0] == OPERATOR_ID and not self._remember(source[0], actor, reply_id):
                raise TeamConflict("This request already replied to another private message. Use a new request_id.")

    def reconcile_send(self, turn_id, arguments):
        """Read a committed pre-upgrade send without ever issuing a new one."""
        scoped = self.source_for_turn(turn_id)
        if scoped is None:
            return None
        source, actor = scoped
        from .collaboration import MemberMessageInput, MessageInput

        try:
            args = json.loads(arguments) if isinstance(arguments, str) else arguments
            body = MemberMessageInput.model_validate(args)
            if body.recipient_id != OPERATOR_ID:
                return None
            # execute_tool binds the goal before computing the message request digest.
            goal = self.chat.goal_for_message(actor.team_id, source["id"])
            if goal and body.goal_id not in (None, goal):
                return None
            if goal:
                body = body.model_copy(update={"goal_id": goal})
            key, digest, _ = self.chat._message_request(actor.team_id, actor, MessageInput(**body.model_dump()))
            receipt = self.chat._replay(key, digest)
        except (ValueError, TeamConflict):
            return None
        if receipt and self._remember(source, actor, receipt["message_id"], legacy_turn=turn_id) == receipt["message_id"]:
            return receipt

    def _existing(self, turn_id, source, actor):
        row = self.db.execute("SELECT reply_id FROM private_chat_reply_receipts WHERE source_id=?",
                              (source["id"],)).fetchone()
        if row:
            return row["reply_id"]
        directly_replied = self.db.execute("""
            SELECT id FROM team_messages WHERE team_id=? AND sender_id=? AND recipient_id=?
                AND reply_to=? AND seq>? ORDER BY seq LIMIT 1
        """, (actor.team_id, actor.id, OPERATOR_ID, source["id"], source["seq"])).fetchone()
        if directly_replied:
            return self._remember(source, actor, directly_replied["id"])
        # Existing turns from older versions may have sent via the tool before
        # the durable association existed. Check its actual delivery receipt.
        rows = self.db.execute("""
            SELECT state, arguments, result FROM execution_receipts WHERE turn_id=? AND name='send_message'
            ORDER BY step, position
        """, (turn_id,)).fetchall()
        for row in rows:
            if row["result"] is not None:
                result = json.loads(row["result"])
                if result.get("ok") and result["result"].get("message_id"):
                    found = self._remember(source, actor, result["result"]["message_id"], legacy_turn=turn_id)
                    if found:
                        return found
                # A rejected request_id may still refer to an older, unrelated reply.
                continue
            if row["state"] != "started":
                continue
            receipt = self.reconcile_send(turn_id, json.loads(row["arguments"]))
            if receipt:
                return receipt["message_id"]
        return None

    def finish(self, turn_id, reply):
        """Runs within the turn's finishing transaction, with no new agent wake."""
        scoped = self.source_for_turn(turn_id)
        if scoped is None:
            return None
        source, actor = scoped
        if source["turn_status"] not in {"completed", "failed", "interrupted"}:
            return None
        if source["turn_status"] != "completed" and self.db.execute("""
            SELECT 1 FROM work_recovery WHERE turn_id=? AND state IN
                ('running','queued','retrying','waiting_human','waiting_approval','waiting_environment')
        """, (turn_id,)).fetchone():
            return None
        existing = self._existing(turn_id, source, actor)
        if existing:
            return existing
        text = _FAILED_RECEIPT
        if source["turn_status"] == "completed":
            # The persisted final body is authoritative, including after a restart.
            if reply != source["turn_reply"]:
                reply = source["turn_reply"]
            text = self._safe_text(actor, reply) if isinstance(reply, str) and reply.strip() else _RECEIPT
        receipt = self.chat._create_message(actor.team_id, actor, recipient=OPERATOR_ID,
                                            text=text, kind="chat", mentions=[], reply_to=source["id"])
        return self._remember(source, actor, receipt["message_id"])
