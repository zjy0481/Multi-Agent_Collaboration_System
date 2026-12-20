"""Lead-declared future deliverables, bound to ordinary confirmed tasks.

Only the dependency graph is automatic. It never grants publication rights,
confirms a proposal, supplies test evidence or approves a task.
"""
from __future__ import annotations

import json
from uuid import uuid4

from .collaboration import CollaborationForbidden, CollaborationInvalid
from .local_auth import Principal
from .teams import TeamConflict, TeamNotFound


MAX_PLAN_REPAIRS_WITHOUT_REGISTRATION = 3


class DeliveryPlan:
    def __init__(self, delegation):
        self.service = delegation
        self.chat = delegation.collaboration
        self.db = delegation.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS planned_deliveries (
                goal_id TEXT NOT NULL REFERENCES team_goals(id),
                item_key TEXT NOT NULL,
                spec TEXT NOT NULL,
                scope_id TEXT NOT NULL UNIQUE,
                proposal_id TEXT UNIQUE REFERENCES delegation_proposals(id),
                task_id TEXT UNIQUE REFERENCES delegation_tasks(id),
                error TEXT,
                PRIMARY KEY(goal_id,item_key)
            );
            CREATE TABLE IF NOT EXISTS plan_notices (
                goal_id TEXT NOT NULL REFERENCES team_goals(id),
                signature TEXT NOT NULL,
                event_id INTEGER NOT NULL REFERENCES collaboration_events(seq),
                PRIMARY KEY(goal_id,signature)
            );
        """)

    def _rows(self, goal_id):
        return self.db.execute("""SELECT d.*, json_extract(v.data,'$.status') AS proposal_status
            FROM planned_deliveries d LEFT JOIN delegation_proposals p ON p.id=d.proposal_id
            LEFT JOIN delegation_versions v ON v.proposal_id=p.id AND v.version=p.current_version
            WHERE d.goal_id=? ORDER BY d.rowid""", (goal_id,)).fetchall()

    @staticmethod
    def _state(row):
        if row["task_id"]:
            return "registered"
        if row["error"] or row["proposal_status"] in ("withdrawn", "rejected"):
            return "needs_revision"
        return "confirming" if row["proposal_id"] else "waiting_registration"

    def can_plan(self, member):
        return member.id == self.chat.teams.get(member.team_id)["lead_member_id"]

    def view(self, team_id, goal_id, actor):
        if not actor.is_operator and actor.id != self.chat.teams.get(team_id)["lead_member_id"]:
            return []
        items = []
        for row in self._rows(goal_id):
            spec = json.loads(row["spec"])
            terms = spec["terms"]
            item = {k: spec[k] for k in ("key", "name", "depends_on", "required")}
            item.update(state=self._state(row), task_id=row["task_id"])
            if row["task_id"]:
                live = self.service._task(team_id, row["task_id"])
                terms = live["terms"]
                item.update(revision=live["revision"], status=self.service.results.status(live))
            elif row["proposal_id"]:
                draft = self.service._proposal(team_id, row["proposal_id"])
                terms = draft["terms"]
            item.update(owner_id=terms["owner_id"], reviewer_id=terms["reviewer_id"])
            if not actor.is_operator:
                item["proposal_id"] = row["proposal_id"]
                if row["error"]:
                    item["error"] = row["error"]
            items.append(item)
        return items

    def missing(self, goal_id, acceptance):
        declared = {d["task_id"] for d in (acceptance or {}).get("required_deliveries", [])}
        return [row["item_key"] for row in self._rows(goal_id)
                if json.loads(row["spec"])["required"] and row["task_id"] not in declared]

    @staticmethod
    def _preserve_checks(spec, terms):
        original = spec["terms"]
        if original.get("verification") == "tests" and terms.get("verification") != "tests":
            raise CollaborationInvalid("Keep the planned test evidence requirement")
        if not set(original["dependency_ids"]).issubset(terms["dependency_ids"]):
            raise CollaborationInvalid("Keep the planned upstream task dependencies")

    def validate_contract(self, record):
        """A normal counteroffer or task update cannot detach the declared delivery chain."""
        if not record.get("id"):
            return
        row = self.db.execute("""SELECT spec FROM planned_deliveries WHERE goal_id=?
                AND (proposal_id=? OR task_id=?)""",
                (record["goal_id"], record["id"], record.get("task_id"))).fetchone()
        if not row:
            return
        spec = json.loads(row["spec"])
        terms = record["terms"]
        self._preserve_checks(spec, terms)
        parents = self.db.execute("""SELECT task_id FROM planned_deliveries
                WHERE goal_id=? AND item_key IN (SELECT value FROM json_each(?))""",
                (record["goal_id"], json.dumps(spec["depends_on"]))).fetchall()
        if any(parent["task_id"] not in terms["dependency_ids"] for parent in parents):
            raise CollaborationInvalid("Keep the upstream tasks named by depends_on in dependency_ids")

    def create(self, actor, body):
        team_id = actor.team_id
        key = (team_id, actor.id, "plan_delivery", body.request_id)
        digest = self.chat._digest(body.model_dump(exclude={"request_id"}))
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            team = self.chat.team(team_id, actor)
            if actor.id != team["lead_member_id"] or actor != self.chat.auth.member(actor.session_id):
                raise CollaborationForbidden("Only the Lead can plan deliveries")
            replay = self.chat._replay(key, digest)
            if replay is not None:
                return replay
            goal, _ = self.service._goal(team_id, actor, body.goal_id, active=True)
            if goal["revision"] != body.expected_revision:
                raise TeamConflict("Goal acceptance revision changed")
            members = {m["member_id"]: Principal(m["member_id"], team_id, m["session_id"])
                       for m in team["members"]}
            existing = {r["item_key"]: r for r in self._rows(body.goal_id)}
            if len(existing.keys() | {i.key for i in body.items}) > 100:
                raise CollaborationInvalid("A goal can plan at most 100 deliveries")
            known = set(existing)
            seen = set()
            for item in body.items:
                if item.key in seen or (item.key in existing and self._state(existing[item.key]) != "needs_revision"):
                    raise TeamConflict("Delivery key already reserved. Inspect get_goal and reuse its proposal.")
                seen.add(item.key)
                if not set(item.depends_on) <= known or item.key in item.depends_on:
                    raise CollaborationInvalid("Dependencies must name earlier delivery keys")
                if item.key in existing:
                    prior = json.loads(existing[item.key]["spec"])
                    self._preserve_checks(prior, item.terms.normalized())
                    if prior["depends_on"] != item.depends_on or prior["required"] != item.required:
                        raise CollaborationInvalid("A replacement keeps the original dependencies and requirement")
                terms = item.terms.normalized()
                scope = uuid4().hex
                # Check the base contract even when the referenced task IDs do not exist yet.
                self.service._validate_terms(team_id, actor, members, {
                    "terms": terms, "required_member_ids": self.service._parties(actor.id, terms),
                    "task_id": None, "source_message_id": goal["source_message_id"], "goal_id": body.goal_id})
                self.db.execute("""INSERT INTO planned_deliveries(goal_id,item_key,spec,scope_id)
                    VALUES (?,?,?,?) ON CONFLICT(goal_id,item_key) DO UPDATE SET spec=excluded.spec,
                    scope_id=excluded.scope_id,proposal_id=NULL,error=NULL""",
                    (body.goal_id, item.key, item.model_dump_json(), scope))
                known.add(item.key)
            self._advance(team_id, body.goal_id, actor, members, strict=True)
            receipt = {"goal_id": body.goal_id, "event_id": self.chat._event(team_id, "goal.planned", body.goal_id),
                       "items": self.view(team_id, body.goal_id, actor)}
            self.chat._save_receipt(key, digest, receipt)
            return receipt

    def _advance(self, team_id, goal_id, lead, members, *, strict=False):
        from .delegation import CreateProposalInput
        rows = self._rows(goal_id)
        bound = {row["item_key"]: row["task_id"] for row in rows if row["task_id"]}
        for row in rows:
            if row["proposal_id"] or row["error"]:
                continue
            spec = json.loads(row["spec"])
            parents = spec["depends_on"]
            if not set(parents) <= bound.keys():
                continue
            terms = spec["terms"]
            terms["dependency_ids"] = sorted(set(terms["dependency_ids"]) | {bound[k] for k in parents})
            self.db.execute("SAVEPOINT planned_proposal")
            try:
                body = CreateProposalInput(request_id=row["scope_id"], goal_id=goal_id,
                                           scope_id=row["scope_id"], terms=terms)
                receipt = self.service._create(team_id, lead, lead.id, members, body, body.terms.normalized(), None)
                self.db.execute("UPDATE planned_deliveries SET proposal_id=? WHERE scope_id=?",
                                (receipt["proposal_id"], row["scope_id"]))
            except (TeamNotFound, TeamConflict, CollaborationForbidden, CollaborationInvalid, ValueError):
                self.db.execute("ROLLBACK TO planned_proposal")
                if strict:
                    raise
                self.db.execute("UPDATE planned_deliveries SET error=? WHERE scope_id=?", (
                    "Check current upstream output grants, parties and inputs. Replace this key using plan_delivery.",
                    row["scope_id"]))
            finally:
                self.db.execute("RELEASE planned_proposal")

    def registered(self, team_id, lead_id, members, task):
        result = self.db.execute("""UPDATE planned_deliveries SET task_id=?
            WHERE goal_id=? AND proposal_id=? AND task_id IS NULL""",
            (task["id"], task["goal_id"], task["proposal_id"]))
        if result.rowcount:
            self._advance(team_id, task["goal_id"], members[lead_id], members)
            self.chat.runtime.recovery.next_sweep = 0

    def prompt(self, goal, actor):
        if goal["status"] != "active" or actor.id != self.chat.teams.get(goal["team_id"])["lead_member_id"]:
            return None
        items = self.view(goal["team_id"], goal["id"], actor)
        if not items:
            # Single-step delegation is still supported. If all initial offers
            # close without an assignee the Lead must make a new arrangement.
            latest = self.db.execute("""SELECT p.id FROM delegation_proposals p
                WHERE p.goal_id=? AND p.task_id IS NULL
                AND NOT EXISTS (SELECT 1 FROM delegation_tasks t WHERE t.goal_id=p.goal_id)
                AND NOT EXISTS (SELECT 1 FROM delegation_proposals d JOIN delegation_versions v
                    ON v.proposal_id=d.id AND v.version=d.current_version
                    WHERE d.goal_id=p.goal_id AND json_extract(v.data,'$.status')='open')
                ORDER BY p.rowid DESC LIMIT 1""", (goal["id"],)).fetchone()
            if not latest:
                return None
            return {"goal_id": goal["id"], "revision": goal["revision"], "needs_handoff": True,
                    "repair_keys": [], "required_deliveries": [],
                    "signature": self.chat._digest(["needs_handoff", goal["revision"], latest["id"]])}
        fixes = [item["key"] for item in items if item["state"] == "needs_revision"]
        acceptance = self.chat.goal_lifecycle._acceptance(goal["id"])
        missing = self.missing(goal["id"], acceptance)
        if not fixes and (not missing or any(i["required"] and not i["task_id"] for i in items)):
            return None
        return {"goal_id": goal["id"], "revision": goal["revision"], "repair_keys": fixes,
                "required_deliveries": [{"task_id": i["task_id"], "name": i["name"]}
                                        for i in items if i["required"] and i["task_id"]],
                "signature": self.chat._digest([goal["revision"], fixes, missing,
                                                [(i["key"], i["proposal_id"], i["task_id"]) for i in items]])}

    def exhausted(self, goal_id, event_id):
        # Count actual Lead decisions, excluding lost notices, retries and
        # clarification answers. A newly registered task is measurable progress.
        count, = self.db.execute("""SELECT count(*) FROM plan_notices n JOIN scheduled_turns s
                ON s.event_id=n.event_id AND s.purpose='goal.plan'
                WHERE n.goal_id=? AND n.event_id<? AND n.event_id>COALESCE((
                    SELECT MAX(e.seq) FROM delegation_tasks t JOIN collaboration_events e ON e.object_id=t.id
                    WHERE t.goal_id=n.goal_id AND e.type='task.assigned'),0)""",
                (goal_id, event_id)).fetchone()
        return count >= MAX_PLAN_REPAIRS_WITHOUT_REGISTRATION

    def repair(self, closed_goal_id=None):
        # Start tracking ordinary offers at the close transaction, never by
        # sweeping all previously rejected proposals after an upgrade.
        for goal in self.db.execute("""SELECT * FROM team_goals g WHERE g.status='active'
                AND (g.id=:closed OR (:closed IS NULL AND (
                    EXISTS (SELECT 1 FROM planned_deliveries p WHERE p.goal_id=g.id)
                    OR EXISTS (SELECT 1 FROM plan_notices n WHERE n.goal_id=g.id))))""",
                {"closed": closed_goal_id}).fetchall():
            lead = self.chat.goal_lifecycle._lead_principal(self.chat.teams.get(goal["team_id"]))
            prompt = self.prompt(goal, lead)
            if not prompt:
                continue
            self.notify(goal, lead, prompt)

    def notify(self, goal, lead, prompt):
        key = (goal["id"], prompt["signature"])
        row = self.db.execute("SELECT event_id FROM plan_notices WHERE goal_id=? AND signature=?", key).fetchone()
        if not row:
            event = self.chat._event(goal["team_id"], "goal.plan_attention", goal["id"])
            self.db.execute("INSERT INTO plan_notices VALUES (?,?,?)", (*key, event))
        else:
            event = row["event_id"]
        self.db.execute("""INSERT OR IGNORE INTO message_deliveries(event_id,message_id,session_id,purpose)
            VALUES (?,?,?,'goal.plan')""", (event, goal["source_message_id"], lead.session_id))
