"""Last resort after normal delivery, wait and retry repair."""

import json
import time

from .collaboration import CollaborationForbidden, CollaborationInvalid
from .teams import TeamNotFound


IDLE_GRACE = 30


class IdleGoals:
    def __init__(self, recovery):
        self.recovery = recovery
        self.db = recovery.db
        self.since = {}

    def quiet(self, goal, except_event=None):
        source = goal["source_message_id"]
        if self.recovery.runtime.model_limits.paused(self.db, source):
            return False
        # Includes environment waits, scheduled backoff and the bounded grace
        # period before an exhausted obligation is failed by its own policy.
        if self.db.execute("""SELECT 1 FROM work_recovery
                WHERE source_id=? AND state!='finished'
                AND NOT (state='blocked' AND reason='blocked' AND next_at IS NULL)""", (source,)).fetchone():
            return False
        return self.recovery.handoffs.no_pending_work(
            goal["team_id"], goal["id"], source, except_event=except_event)

    def prompt(self, goal, actor):
        chat = self.recovery.collaboration
        team = chat.teams.get(goal["team_id"])
        if goal["status"] != "active" or actor.id != team["lead_member_id"]:
            return None
        # Only durable business transitions may create a new notice. Neither
        # message text, tool activity nor elapsed time changes the signature.
        tasks = []
        for row in self.db.execute("""SELECT r.data FROM delegation_tasks t
                JOIN delegation_revisions r ON r.task_id=t.id AND r.revision=t.revision
                WHERE t.goal_id=? ORDER BY t.id""", (goal["id"],)):
            task = json.loads(row["data"])
            if chat.delegation._can_read(goal["team_id"], actor, task):
                tasks.append({"task_id": task["id"], "revision": task["revision"],
                              "status": chat.delegation.results.status(task)})
        proposals = [tuple(r) for r in self.db.execute("""SELECT p.id,p.current_version,
                json_extract(v.data,'$.status') FROM delegation_proposals p
                JOIN delegation_versions v ON v.proposal_id=p.id AND v.version=p.current_version
                WHERE p.goal_id=? ORDER BY p.id""", (goal["id"],))]
        return {"goal_id": goal["id"], "revision": goal["revision"], "idle_tasks": tasks,
                "signature": "idle:" + chat._digest([goal["revision"], tasks, proposals])}

    def repair(self, *, now=None):
        now = time.monotonic() if now is None else now
        chat = self.recovery.collaboration
        observed = {}
        for goal in self.db.execute("SELECT * FROM team_goals WHERE status='active'").fetchall():
            try:
                if not self.quiet(goal):
                    continue
                lead = chat.goal_lifecycle._lead_principal(chat.teams.get(goal["team_id"]))
                chat.get_message(goal["team_id"], lead, goal["source_message_id"])
                prompt = self.prompt(goal, lead)
                if not prompt:
                    continue
                key = (goal["id"], prompt["signature"])
                observed[key] = self.since.get(key, now)
                if now - observed[key] >= IDLE_GRACE:
                    chat.delegation.plan.notify(goal, lead, prompt)
            except (TeamNotFound, CollaborationForbidden, CollaborationInvalid):
                continue
        self.since = observed
