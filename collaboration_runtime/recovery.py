"""Durable recovery for authoritative deliveries. All writes use the caller's transaction."""
from __future__ import annotations

import json
import random
import time

from .collaboration import CollaborationForbidden, CollaborationInvalid
from .decision_scope import decision_step_limit, delivery_scope, is_conversation
from .focus import parse_plan
from .goal_idle import IdleGoals
from .handoffs import Handoffs
from .journal import WORK_TURNS
from .progress import OWNER_DELIVERIES
from .recovery_budget import MAX_CONSECUTIVE_FAILURES, MAX_UNFINISHED_STOPS, RecoveryBudgets
from .teams import TeamNotFound
from .waits import repair_waits
from .workflow import iso
from .work_scan import repair_task_deliveries


STEP_LIMIT_ERROR = "Turn exceeded its model step limit"
PLAN_LIMIT_ERROR = "Delivery replanning did not produce a registered task"
REVIEW_INCOMPLETE_ERROR = "Review ended without a formal decision"
REVIEW_BLOCKED_ERROR = "Review needs Lead coordination"
RETRY_EVENT_TYPES = {STEP_LIMIT_ERROR: "model.step_limit", REVIEW_INCOMPLETE_ERROR: "review.incomplete"}
READY_TO_SUBMIT = {"assigned", "ready", "returned"}
LEASE_SECONDS = 45
OWNER_STEPS = 200
DIRECTED_STEPS = 40
REPLAN_STEPS = 20


class RetryRejected(Exception):
    def __init__(self, detail, status=409, *, budget_exhausted=False):
        super().__init__(detail)
        self.status = status
        self.budget_exhausted = budget_exhausted


class Recovery:
    """Keep time-based work out of the model queue until a retry is due."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.db = runtime.db
        self.next_sweep = 0
        self.next_heartbeat = 0
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS work_recovery (
                turn_id TEXT PRIMARY KEY REFERENCES turns(id),
                source_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                generation INTEGER NOT NULL,
                attempts INTEGER NOT NULL,
                state TEXT NOT NULL,
                reason TEXT NOT NULL,
                next_at REAL,
                updated_at REAL NOT NULL,
                action_key TEXT,
                lease_until REAL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS active_work_key ON work_recovery(action_key)
                WHERE state IN ('running','queued','retrying','blocked');
            CREATE TABLE IF NOT EXISTS consumed_notices (
                event_id INTEGER NOT NULL,
                session_id TEXT NOT NULL,
                purpose TEXT NOT NULL,
                PRIMARY KEY (event_id, session_id, purpose)
            );
            CREATE INDEX IF NOT EXISTS recovery_action ON work_recovery(action_key);
            CREATE INDEX IF NOT EXISTS recovery_due ON work_recovery(state, next_at);
            CREATE INDEX IF NOT EXISTS recovery_source ON work_recovery(source_id, updated_at);
        """)
        self.budgets = RecoveryBudgets(self)
        self.handoffs = Handoffs(self)
        self.idle = IdleGoals(self)

    @property
    def collaboration(self):
        return self.runtime.collaboration

    def scheduled(self, turn_id):
        return self.db.execute("""
            SELECT t.id, t.role, t.status, t.error, d.status AS delivery_status, d.message_id,
                   d.event_id, d.purpose, m.team_id, m.kind
            FROM turns t JOIN scheduled_turns s ON s.turn_id=t.id
            JOIN message_deliveries d USING(event_id, session_id, purpose)
            JOIN team_messages m ON m.id=d.message_id WHERE t.id=?
        """, (turn_id,)).fetchone()

    @staticmethod
    def assignment_source(payload):
        message = payload['message']
        if (payload.get('delivery', {}).get('purpose') == 'clarification.resume'
                and payload.get('work_purpose') in (None, 'goal.active')):
            message = payload.get('source_message') or message
        return message['id'] if message.get('kind') == 'assignment' else None

    def _source(self, work, payload):
        if assignment := self.assignment_source(payload):
            return assignment
        goal = (payload.get('task') or payload.get('proposal') or
                payload.get('next_goal_activation') or {}).get('goal_id')
        if not goal:
            goal, _ = self.collaboration.goal_scope_for_message(work['team_id'], work['message_id'])
        row = self.db.execute("SELECT source_message_id FROM team_goals WHERE team_id=? AND id=?",
                              (work['team_id'], goal)).fetchone()
        return row[0] if row else None

    def _owns_registration(self, turn_id, actor, proposal):
        """Only the registering turn may consume its receipt and plan the next dependency."""
        from .delegation_tools import ProposalVersionTool

        registration = proposal.get('registration')
        if not turn_id or not registration or proposal['status'] != 'registered':
            return False
        task = self.collaboration.delegation._visible_task(actor.team_id, actor, registration['task_id'])
        if task['revision'] != registration['revision'] or task['registrar_id'] != actor.id:
            return False
        operation = 'update_task' if proposal['task_id'] else 'assign_task'
        for row in self.db.execute("""SELECT state,arguments,result FROM execution_receipts
                WHERE turn_id=? AND name=?""", (turn_id, operation)):
            if row['state'] == 'completed':
                result = json.loads(row['result'])
                if result.get('ok') and result['result'] == registration:
                    return True
                continue
            # The business transaction may commit immediately before the journal update.
            try:
                args = ProposalVersionTool.model_validate_json(json.loads(row['arguments']))
            except (TypeError, ValueError):
                continue
            if args.proposal_id != proposal['id'] or args.expected_version != proposal['version']:
                continue
            saved = self.db.execute("""SELECT receipt FROM collaboration_requests WHERE team_id=?
                    AND actor_id=? AND operation=? AND request_id=?""",
                    (actor.team_id, actor.id, operation, args.request_id)).fetchone()
            if saved and json.loads(saved['receipt']) == registration:
                return True
        return False

    def current(self, work, payload, *, preserve_closure_budget=False, consuming_receipt=False):
        """Check durable facts again after waiting, including for a manual retry."""
        actor = self.collaboration.auth.member(work['role'])
        if not actor or actor.team_id != work['team_id']:
            return False
        if work['id'] and self.collaboration.promoted_chat_assignment_for_turn(work['id']):
            return False
        if work['id'] and self.runtime.journal.confirming_goal(work['id']):
            # The close transaction has already committed. An interrupted
            # confirmation resumes via its journal, never as a new decision.
            return False
        try:
            self.collaboration.get_message(actor.team_id, actor, work['message_id'])
            if self.db.execute("""SELECT 1 FROM human_questions
                    WHERE work_event_id=? AND session_id=? AND work_purpose=?
                    AND answer_message_id IS NULL AND closed_at IS NULL""",
                    (work['event_id'], work['role'], work['purpose'])).fetchone():
                return False
            delegation = self.collaboration.delegation
            if prompt := payload.get('plan_action'):
                goal, _ = delegation._goal(actor.team_id, actor, prompt['goal_id'])
                if 'idle_tasks' in prompt:
                    return self.idle.prompt(goal, actor) == prompt
                return delegation.plan.prompt(goal, actor) == prompt
            if activation := payload.get('next_goal_activation'):
                lifecycle = self.collaboration.goal_lifecycle
                return (actor.id == self.collaboration.teams.get(actor.team_id)['lead_member_id']
                        and lifecycle.next_eligible_queued_goal(actor.team_id) == activation)
            if confirmation := payload.get('goal_close_confirmation'):
                goal_id = payload.get("goal_id") or payload["task"]["goal_id"]
                if preserve_closure_budget:
                    # During bookkeeping a question can suspend an existing
                    # plan, never reset it. Executing work always requires
                    # the live confirmation, including after a restart.
                    lifecycle = self.collaboration.goal_lifecycle
                    goal = lifecycle.get_goal(actor.team_id, actor, goal_id)
                    preview = goal.get('close_preview')
                    return bool(preview and goal['acceptance'] and confirmation == lifecycle.approval_digest(
                        goal_id, goal['acceptance'], preview['approvals']))
                return confirmation == self._confirmation(actor, goal_id, work['event_id'])
            task = payload.get('task')
            if task:
                live = delegation._visible_task(actor.team_id, actor, task['id'])
                if (live['revision'] != task['revision']
                        or not self.collaboration.goal_lifecycle.scope_is_open(live['goal_id'])):
                    return False
                status = delegation.results.status(live)
                if recheck := payload.get('recheck'):
                    return delegation.results.recheck_context(live, actor) == recheck
                if payload.get('review_request'):
                    original = payload['review_request']['submission']['id']
                    latest = delegation.results._latest(task['id'], task['revision'])
                    return (actor.id == live['terms']['reviewer_id'] and status == 'pending_review'
                            and latest is not None and latest['id'] == original
                            and delegation.results._can_read_versions(actor.team_id, actor, latest))
                purpose = payload.get('work_purpose', work['purpose'])
                if purpose == 'task.replan':
                    return self.handoffs.current(live, actor, payload)
                if purpose in OWNER_DELIVERIES:
                    if actor.id != live['terms']['owner_id'] or status not in READY_TO_SUBMIT:
                        return False
                    if ('dependency_outputs' in payload and
                            payload['dependency_outputs'] != delegation.results._owner_outputs(live)):
                        return False
                    if purpose == 'task.returned':
                        latest = delegation.results._latest(task['id'], task['revision'])
                        return bool(latest and status == 'returned' and
                                    latest['id'] == payload.get('result_reference', {}).get('submission_id'))
                    return status != 'returned'
                if payload.get('acceptance_needed'):
                    team = self.collaboration.teams.get(actor.team_id)
                    if actor.id != team['lead_member_id'] or status != 'accepted':
                        return False
                    goal = self.collaboration.goal_lifecycle.get_goal(actor.team_id, actor, live['goal_id'])
                    return (not (goal.get('acceptance') or {}).get('required_deliveries') or
                            bool(goal.get('close_preview', {}).get('confirmation')))
                if payload.get('goal_close_ready'):
                    context = delegation.execution_context(work['message_id'], actor)
                    return bool(context and context.get('goal_close_ready'))
            proposal = payload.get('proposal')
            if proposal:
                live = delegation._visible_proposal(actor.team_id, actor, proposal['id'])
                if live['version'] != proposal['version']:
                    return False
                if live['status'] != 'open' and not (
                        consuming_receipt and self._owns_registration(work['id'], actor, live)):
                    return False
            source = self._source(work, payload)
            if source:
                if self.db.execute("SELECT 1 FROM goal_terminal_facts WHERE source_message_id=?", (source,)).fetchone():
                    return False
            return True
        except (TeamNotFound, CollaborationForbidden, CollaborationInvalid):
            return False

    def _set(self, turn_id, state, reason, *, next_at=None):
        now = time.time()
        self.db.execute("""UPDATE work_recovery SET state=?, reason=?, next_at=?, updated_at=?
                           WHERE turn_id=?""", (state, reason, next_at, now, turn_id))
        timing = {"expires_at": iso(next_at)} if reason == "handoff" else {"next_attempt_at": iso(next_at)}
        self.runtime._event(turn_id, "work.transition", state=state, reason=reason, occurred_at=iso(now), **timing)

    def retire_promoted(self, turn_id):
        # Never discard an interrupted external write because the chat became a task.
        unknown = self.db.execute("SELECT 1 FROM execution_receipts WHERE turn_id=? AND state='started'",
                                  (turn_id,)).fetchone()
        if unknown:
            self.runtime._write_finish(turn_id, 'needs_reconciliation', error='Prior tool outcome needs verification')
        else:
            self.runtime._event(turn_id, 'work.promoted', occurred_at=iso(time.time()))
            self.runtime._write_finish(turn_id, 'interrupted', error='Continued in the formal assignment')

    def retire_obsolete(self, turn_id, payload=None):
        work = self.scheduled(turn_id)
        if not work or self.runtime.journal.confirming_goal(turn_id):
            return False
        if self.collaboration.promoted_chat_assignment_for_turn(turn_id):
            self.retire_promoted(turn_id)
            return True
        if payload is None:
            if work['purpose'] not in (*OWNER_DELIVERIES, 'task.submitted', 'task.approved',
                                       'delegation.proposal', 'clarification.resume', 'git.result', 'task.needs_recheck',
                                       'task.replan', 'goal.close_ready', 'goal.plan'):
                return False
            payload = json.loads(self.runtime.journal.checkpoint(turn_id)['history'][0]['content'])
        purpose = payload.get('work_purpose', work['purpose'])
        if purpose not in (*OWNER_DELIVERIES, 'task.submitted', 'delegation.proposal', 'task.approved',
                           'task.needs_recheck', 'task.replan', 'goal.close_ready', 'goal.plan'):
            return False
        if self.current(work, payload, consuming_receipt=True):
            return False
        self._retire(turn_id)
        return True

    def _retire(self, turn_id):
        self.runtime._event(turn_id, 'work.obsolete', occurred_at=iso(time.time()))
        unknown = self.db.execute("SELECT 1 FROM execution_receipts WHERE turn_id=? AND state='started'",
                                  (turn_id,)).fetchone()
        if unknown:
            self.runtime._write_finish(turn_id, 'needs_reconciliation', error='Prior tool outcome needs verification')
        else:
            self.runtime._write_finish(turn_id, 'completed', reply='The earlier work is no longer current.')

    def awaiting_answer_processing(self, actor, goal_id, except_event=-1):
        """A stored answer is not processed until its Lead has consumed it."""
        # Discarding an obsolete tool completes the delivery, not necessarily
        # the work. Only a finished plan releases the answer, even after all
        # retries were spent. A pending delivery may not have a plan yet.
        rows = self.db.execute("""
            SELECT d.message_id FROM message_deliveries d
            JOIN team_messages m ON m.id=d.message_id
            LEFT JOIN scheduled_turns s USING(event_id,session_id,purpose)
            LEFT JOIN work_recovery w ON w.turn_id=s.turn_id
            WHERE d.session_id=? AND m.team_id=? AND d.event_id<>?
              AND d.purpose IN ('clarification.resume','clarification.correction','message.correction')
              AND (d.status IN ('pending','running','yielded','needs_reconciliation') OR w.state<>'finished')
        """, (actor.session_id, actor.team_id, except_event))
        return any(self.collaboration.goal_for_message(actor.team_id, row[0]) == goal_id for row in rows)

    def _confirmation(self, actor, goal_id, except_event=-1):
        team = self.collaboration.teams.get(actor.team_id)
        if (goal_id and actor.id == team['lead_member_id']
                and not self.awaiting_answer_processing(actor, goal_id, except_event)):
            goal = self.collaboration.goal_lifecycle.get_goal(actor.team_id, actor, goal_id)
            return goal.get("close_preview", {}).get("confirmation")

    def _intent(self, delivery, payload, actor, *, resuming=None):
        """Return a durable action key, None for ordinary messages, or False for obsolete notices."""
        purpose = payload.get('work_purpose', delivery['purpose'])
        task = payload.get('task')
        proposal = payload.get('proposal')
        if activation := payload.get('next_goal_activation'):
            return ['activate', activation['goal_id'], activation['expected_revision']]
        if purpose == 'goal.plan':
            goal = self.db.execute("SELECT * FROM team_goals WHERE source_message_id=? AND team_id=?",
                                   (payload.get('work_message_id', payload['message']['id']), actor.team_id)).fetchone()
            event = payload.get("work_event_id", delivery["event_id"])
            notice = self.db.execute("SELECT signature FROM plan_notices WHERE event_id=? AND goal_id=?",
                                     (event, goal["id"])).fetchone() if goal else None
            if not notice:
                return False
            if notice["signature"].startswith("idle:"):
                if not resuming and "work_event_id" not in payload and not self.idle.quiet(goal, event):
                    # Another delivery won the race. A later quiet scan may
                    # issue a replacement since this notice never ran.
                    self.db.execute("DELETE FROM plan_notices WHERE event_id=?", (event,))
                    return False
                prompt = self.idle.prompt(goal, actor)
            else:
                prompt = self.collaboration.delegation.plan.prompt(goal, actor)
            if not prompt or notice["signature"] != prompt["signature"]:
                return False
            payload['plan_action'] = prompt
            return ['plan', goal['id'], prompt['signature']]
        if purpose == 'goal.close_ready':
            goal_id = payload.get("goal_id")
            if not (confirmation := self._confirmation(actor, goal_id, delivery['event_id'])):
                return False
            payload.update(goal_close_ready=True, goal_close_confirmation=confirmation)
            return ['close', goal_id, confirmation]
        if purpose == 'task.replan':
            work = dict(delivery, role=actor.session_id, id=delivery.get('turn_id'))
            if not task or not self.current(work, payload):
                return False
            row = self.handoffs.origin(payload)
            payload['blocker'] = self.handoffs.describe(row)
            return ['replan', task['id'], task['revision'], row['notice_id']]
        if purpose == 'task.needs_recheck':
            recheck = payload.get('recheck')
            work = dict(delivery, role=actor.session_id, id=delivery.get('turn_id'))
            if not task or not recheck or not self.current(work, payload):
                return False
            return ['recheck', task['id'], task['revision'], self.collaboration._digest(recheck)]
        if purpose == 'task.model_unavailable':
            return False
        if purpose == 'task.approved' and not payload.get('goal_close_ready'):
            team = self.collaboration.teams.get(actor.team_id)
            if not task or actor.id != team['lead_member_id']:
                return False
            # The Lead still needs to define acceptance when the main work has landed.
            service = self.collaboration.delegation
            live = service._visible_task(actor.team_id, actor, task['id'])
            if (live['revision'] != task['revision'] or service.results.status(live) != 'accepted'
                    or not self.collaboration.goal_lifecycle.scope_is_open(live['goal_id'])):
                return False
            goal = self.collaboration.goal_lifecycle.get_goal(actor.team_id, actor, live['goal_id'])
            if (goal.get('acceptance') or {}).get('required_deliveries'):
                return False
            payload['acceptance_needed'] = True
            return ['acceptance', task['goal_id'], goal['goal']['revision']]
        if not task and purpose in (*OWNER_DELIVERIES, 'task.submitted'):
            return False
        if task and purpose in (*OWNER_DELIVERIES, 'task.submitted', 'task.approved'):
            if purpose == 'task.submitted' and not payload.get('review_request'):
                return False
            work = dict(delivery, role=actor.session_id, id=delivery.get('turn_id'))
            if not self.current(work, payload):
                return False
            if purpose == 'task.approved':
                confirmation = self._confirmation(actor, task['goal_id'])
                if not confirmation:
                    return False
                payload['goal_close_confirmation'] = confirmation
                return ['close', task['goal_id'], confirmation]
            if purpose == 'task.submitted':
                request = payload['review_request']
                return ['review', task['id'], task['revision'], request['submission']['id']]
            ref = payload.get('result_reference', {})
            basis = self.collaboration._digest(payload.get('dependency_outputs', {}))
            return ['owner', task['id'], task['revision'], ref.get('submission_id'), basis]
        if purpose == 'delegation.proposal' and proposal:
            service = self.collaboration.delegation
            live = service._visible_proposal(actor.team_id, actor, proposal['id'])
            if live['version'] != proposal['version'] or live['status'] == 'superseded':
                return False
            if live['status'] == 'registered':
                # Recover only this turn's committed registration. Keep
                # the original participant's budget if they also confirmed it.
                if not resuming or not self._owns_registration(resuming, actor, live):
                    return False
                prior = self.db.execute("""SELECT w.action_key FROM scheduled_turns s
                    JOIN work_recovery w USING(turn_id) WHERE s.event_id=? AND s.session_id=?
                    AND s.purpose='delegation.proposal'""",
                    (payload.get('work_event_id'), actor.session_id)).fetchone()
                confirm = ['confirm', proposal['id'], proposal['version']]
                if prior and prior[0] and json.loads(prior[0]) == [actor.session_id, *confirm]:
                    return confirm
                return ['dispatch', proposal['id'], proposal['version']]
            if live['status'] == 'open':
                if service._proposal_action(live, actor.id):
                    return ['dispatch', proposal['id'], proposal['version']]
                if actor.id in live['confirmation_ids'] or actor.id not in live['required_member_ids']:
                    return False
                return ['confirm', proposal['id'], proposal['version']]
        if assignment := self.assignment_source(payload):
            if actor.id != self.collaboration.teams.get(actor.team_id)['lead_member_id']:
                payload['assignment_observer'] = True
                return None
            if self.db.execute("SELECT 1 FROM goal_terminal_facts WHERE source_message_id=?",
                               (assignment,)).fetchone():
                return False
            if purpose == 'goal.active':
                return ['handoff', assignment]
            return ['assignment', assignment]
        if purpose in ('clarification.resume', 'clarification.correction', 'message.correction'):
            return ['clarification', delivery['message_id']]
        if purpose == 'message' and payload['message']['kind'] == 'progress':
            # Only an explicit mention creates an action, including in a group.
            # This also retires old unaddressed progress notifications on upgrade.
            if actor.id not in payload['message'].get('mentions', []):
                return False
        return None

    def prepare(self, delivery, payload, actor, *, resuming=None):
        intent = self._intent(delivery, payload, actor, resuming=resuming)
        if intent:
            key = json.dumps([actor.session_id, *intent], separators=(',', ':'))
            if not self.db.execute("""SELECT 1 FROM work_recovery WHERE action_key=? AND turn_id IS NOT ?
                    AND state IN ('running','queued','retrying','blocked','waiting_human','waiting_approval','waiting_environment')""",
                    (key, resuming)).fetchone():
                return key
            intent = False
        if (delivery['purpose'] == 'clarification.resume' and
                payload.get('work_purpose') in ('goal.close_ready', 'task.approved')):
            # Another question or an older retry may own the close decision.
            # Still process this user message independently, exactly once.
            for field in ('goal_close_ready', 'goal_close_confirmation', 'acceptance_needed'):
                payload.pop(field, None)
            return json.dumps([actor.session_id, 'clarification', delivery['message_id']], separators=(',', ':'))
        return intent

    def restore_proposal(self, turn, payload, actor):
        """Older answer turns could be observers with no durable confirmation obligation."""
        if self.retire_obsolete(turn.id, payload):
            return False
        key = self.prepare(payload['delivery'], payload, actor, resuming=turn.id)
        if not key:
            # This participant already decided, or another delivery owns the decision.
            self._retire(turn.id)
            return False
        if not self.db.execute("SELECT 1 FROM work_recovery WHERE turn_id=? AND action_key=?",
                               (turn.id, key)).fetchone():
            self.claim(key, turn.id, payload, generation=turn.generation)
        return True

    def claim(self, key, turn_id, payload, *, generation=1):
        if not key:
            return
        work = self.scheduled(turn_id)
        source = self._source(work, payload)
        if not source:
            return
        now = time.time()
        # Preserve the absolute step and audit totals across answers and approvals.
        prior_step, attempts = self.db.execute("""
            SELECT COALESCE(MAX(c.step),0), COALESCE(MAX(r.attempts),0) FROM work_recovery r
            JOIN execution_checkpoints c USING(turn_id) WHERE r.action_key=?""", (key,)).fetchone()
        if prior_step:
            checkpoint = self.runtime.journal.checkpoint(turn_id)
            total = prior_step + checkpoint['step']
            if checkpoint['phase'] == 'tools':
                # Preserve the old receipt identity through any restart in the batch.
                # Consume this carried budget exactly once at the next model boundary.
                payload['step_after_batch'] = total
                checkpoint['history'][0]['content'] = json.dumps(payload, ensure_ascii=False)
                self.runtime.journal.advance(turn_id, generation, checkpoint['step'], 'tools', checkpoint['history'])
            else:
                self.db.execute("UPDATE execution_checkpoints SET step=? WHERE turn_id=?", (total, turn_id))
        self.db.execute("""INSERT INTO work_recovery
            (turn_id, source_id, session_id, generation, attempts, state, reason, updated_at, action_key, lease_until)
            VALUES (?,?,?,?,?,'running','started',?,?,?)
            ON CONFLICT(turn_id) DO UPDATE SET source_id=excluded.source_id, action_key=excluded.action_key,
                attempts=MAX(work_recovery.attempts,excluded.attempts), generation=excluded.generation,
                lease_until=excluded.lease_until, updated_at=excluded.updated_at""",
            (turn_id, source, work['role'], generation, attempts, now, key, now + LEASE_SECONDS))
        self.budgets.on_claim(key)
        if work["purpose"] == "task.replan":
            # Once claimed, the handoff no longer needs a pickup deadline.
            self.db.execute("""UPDATE work_recovery SET next_at=NULL WHERE reason='handoff'
                AND (turn_id,generation) IN (SELECT turn_id,generation FROM work_handoffs WHERE notice_id=?)""",
                (work["message_id"],))

    def formal_work(self, turn_id, scope):
        """Only a durable assignment obligation may renew its execution window."""
        return bool(scope and not is_conversation(scope) and self.db.execute("""
            SELECT 1 FROM work_recovery WHERE turn_id=? AND action_key IS NOT NULL
                AND json_extract(action_key,'$[1]')!='clarification'
        """, (turn_id,)).fetchone())

    def work_window(self, turn_id, payload):
        """Absolute decision limit and any Lead direction inherited from a prior turn."""
        if payload.get("work_purpose", payload["delivery"]["purpose"]) == "task.replan":
            return REPLAN_STEPS, None
        # Only an authenticated resume_work creates this event. An answer or
        # process restart inherits both the original step and the direction.
        row = self.db.execute(f"""
            SELECT turn_id, json_extract(payload, '$.step') FROM events
            WHERE turn_id IN ({WORK_TURNS}) AND type='work.directed'
            ORDER BY seq DESC LIMIT 1
        """, {"turn": turn_id}).fetchone()
        origin, directed_step = row or (None, None)
        direction = None
        if origin and origin != turn_id:
            # Bind the direction to the confirmed Lead receipt, including for
            # pre-upgrade checkpoints. User-supplied JSON is never authoritative.
            receipt = self.db.execute("""
                SELECT x.arguments FROM work_handoffs h
                JOIN work_recovery r ON r.action_key=json_array(h.lead_session,'replan',h.task_id,h.revision,h.notice_id)
                JOIN execution_receipts x ON x.turn_id=r.turn_id
                WHERE h.turn_id=? AND h.outcome='resumed' AND x.name='resume_work'
                  AND x.state='completed' AND json_extract(x.result,'$.ok')=1
                ORDER BY h.generation DESC LIMIT 1
            """, (origin,)).fetchone()
            if receipt:
                direction = parse_plan(json.loads(json.loads(receipt[0])))
        if payload.get("review_request"):
            return None, direction  # ReviewWindow owns the formal review decision.
        limit = OWNER_STEPS if directed_step is None else max(OWNER_STEPS, directed_step + DIRECTED_STEPS)
        return limit, direction

    def checkpoint_window(self, turn, payload, step, history, limit):
        """Yield the session between decisions, without spending a retry or replaying tools."""
        work = self.scheduled(turn.id)
        if not self._unfinished(work, payload) and not self.runtime.journal.checkpoint(turn.id)["pending"]:
            self.runtime._write_finish(turn.id, "completed", history=history)
            return
        if limit is not None and step >= limit:
            # The normal step-limit path checks outstanding effects, issues a
            # bounded Lead handoff, or terminates an exhausted replan.
            self.runtime._event(turn.id, "model.step_limit", generation=turn.generation, step=step,
                                limit=limit, task_id=(payload.get("task") or {}).get("id"),
                                purpose=payload.get("work_purpose", work["purpose"]))
            self.runtime._write_finish(turn.id, "failed", error=STEP_LIMIT_ERROR)
            return
        self.runtime._event(turn.id, "work.checkpoint", generation=turn.generation, step=step)
        self.continue_checkpoint(turn.id, "checkpoint")

    def continue_checkpoint(self, turn_id, reason):
        # Queue without acquiring the session: it may already have other work.
        self.db.execute("UPDATE turns SET status='yielded',error=NULL WHERE id=?", (turn_id,))
        self.db.execute("""UPDATE message_deliveries SET status='running'
            WHERE (event_id,session_id,purpose) IN
            (SELECT event_id,session_id,purpose FROM scheduled_turns WHERE turn_id=?)""", (turn_id,))
        self._set(turn_id, "queued", reason)

    def resolve_wait(self, event_id, session_id, purpose):
        # An unrelated delivery's answer may also unblock a pending close.
        self.next_sweep = 0
        row = self.db.execute("""SELECT w.turn_id FROM work_recovery w JOIN scheduled_turns s ON s.turn_id=w.turn_id
            WHERE s.event_id=? AND s.session_id=? AND s.purpose=?
              AND w.state IN ('waiting_human','waiting_approval') AND w.next_at IS NULL""", (event_id, session_id, purpose)).fetchone()
        if row:
            self._set(row['turn_id'], 'finished', 'finished')

    def resume(self, turn_id, generation):
        self.db.execute("""UPDATE work_recovery SET generation=?, lease_until=?, state='running',
                           reason=CASE WHEN reason IN ('budget','checkpoint') THEN 'resuming' ELSE reason END,
                           updated_at=? WHERE turn_id=? AND state IN ('running', 'queued')""",
                        (generation, time.time() + LEASE_SECONDS, time.time(), turn_id))

    def _unfinished(self, work, payload):
        if not self.current(work, payload, preserve_closure_budget=True):
            return False
        purpose = payload.get('work_purpose', work['purpose'])
        if purpose == 'goal.plan':
            return True
        if purpose == 'task.replan':
            return not self.handoffs.proposed_revision(self.handoffs.origin(payload))
        if (purpose in OWNER_DELIVERIES or payload.get('goal_close_ready') or payload.get('acceptance_needed')
                or payload.get('review_request') or payload.get('next_goal_activation') or payload.get('recheck')):
            return True
        if purpose == 'delegation.proposal' and payload.get('proposal'):
            actor = self.collaboration.auth.member(work['role'])
            service = self.collaboration.delegation
            proposal = service._visible_proposal(actor.team_id, actor, payload['proposal']['id'])
            return bool(service._proposal_action(proposal, actor.id) or
                        actor.id in set(proposal['required_member_ids']) - set(proposal['confirmation_ids']))
        source = payload.get('source_message') or payload['message']
        if source.get('kind') == 'assignment':
            # A queued goal already has a future wake. Active goals need a concrete handoff.
            goal = self.db.execute("SELECT id, status FROM team_goals WHERE source_message_id=?",
                                   (source['id'],)).fetchone()
            if not goal:
                return True
            if goal['status'] != 'active':
                return False
            return not self.db.execute("""SELECT 1 FROM delegation_proposals WHERE goal_id=?
                                          UNION ALL SELECT 1 FROM delegation_tasks WHERE goal_id=? LIMIT 1""",
                                       (goal['id'], goal['id'])).fetchone()
        return False

    def context_blocked(self, turn_id):
        return self.db.execute("""SELECT 1 FROM execution_checkpoints c JOIN events e ON e.turn_id=c.turn_id
                WHERE c.turn_id=? AND c.phase='model' AND e.type='model.failed'
                AND json_extract(e.payload,'$.generation')=c.generation
                AND json_extract(e.payload,'$.context_overflow')=1
                AND NOT EXISTS (SELECT 1 FROM execution_receipts WHERE turn_id=c.turn_id AND state='started')""",
                (turn_id,)).fetchone() is not None

    def finished(self, turn_id, status):
        if status in ('recoverable', 'waiting_environment'):
            return
        if self.db.execute("""SELECT 1 FROM scheduled_turns WHERE turn_id=? AND purpose IN
                ('clarification.resume','clarification.correction','message.correction')""", (turn_id,)).fetchone():
            self.next_sweep = 0
        prior = self.db.execute("SELECT * FROM work_recovery WHERE turn_id=?", (turn_id,)).fetchone()
        budget_row = None
        if prior and prior['action_key']:
            budget_row = self.budgets.observe(turn_id, prior['action_key'])
        if prior and prior['state'] == 'waiting_environment':
            self.runtime.environment.end(turn_id, 'superseded')
        if not prior and status != 'failed':
            return
        if status == 'yielded':
            self._set(turn_id, 'queued', 'queued')
            return
        if status in ('waiting_human', 'waiting_approval'):
            # The approval or answer may have arrived between the tool commit
            # and this finalization, including while the process was down.
            if self.scheduled(turn_id)['delivery_status'] == 'resolved':
                self._set(turn_id, 'finished', 'finished')
            else:
                self._set(turn_id, status, status)
            return
        if status == 'needs_reconciliation':
            self._set(turn_id, 'blocked', 'uncertain')
            return
        work = self.scheduled(turn_id)
        if not work:
            return
        checkpoint = self.runtime.journal.checkpoint(turn_id)
        payload = json.loads(checkpoint['history'][0]['content'])
        if not prior:
            if (work['purpose'] not in (*OWNER_DELIVERIES, 'task.submitted', 'delegation.proposal',
                                        'clarification.resume', 'clarification.correction', 'message.correction')
                    and not payload.get('goal_close_ready') and work['kind'] != 'assignment'):
                return
            if payload.get('assignment_observer'):
                return
            source = self._source(work, payload)
            if not source:
                return
            self.db.execute("""INSERT INTO work_recovery
                (turn_id, source_id, session_id, generation, attempts, state, reason, updated_at)
                VALUES (?,?,?,?,0,'running','started',?)""",
                (turn_id, source, work['role'], checkpoint['generation'], time.time()))
        replan = payload.get('work_purpose', work['purpose']) == 'task.replan'
        if replan and status in ('completed', 'failed') and self.current(work, payload):
            row = self.handoffs.origin(payload)
            if self.handoffs.proposed_revision(row):
                self.db.execute("UPDATE work_handoffs SET outcome='revision' WHERE notice_id=?", (row['notice_id'],))
                self._set(row['turn_id'], 'blocked', 'revision')
                self._set(turn_id, 'finished', 'finished')
                return
        if status == 'completed':
            if not self._unfinished(work, payload):
                self._set(turn_id, 'finished', 'finished')
                return
            kind = 'work.unfinished'
            self.runtime._event(turn_id, kind, generation=checkpoint['generation'])
        elif status != 'failed' or not self.current(work, payload, preserve_closure_budget=True):
            self._set(turn_id, 'finished', 'superseded')
            return
        elif work['error'] == REVIEW_BLOCKED_ERROR and payload.get('review_request'):
            if not self.handoffs.issue(work, payload, 'review.blocked'):
                self.handoffs.fail(turn_id)
            return
        else:
            try:
                kind = self._failure(work, checkpoint)
            except RetryRejected:
                kind = 'context_overflow' if self.context_blocked(turn_id) else None
        attempts = prior['attempts'] if prior else 0
        if kind in ('work.unfinished', 'review.incomplete'):
            streak = self.budgets.unfinished_streak(turn_id)
            exhausted = streak >= MAX_UNFINISHED_STOPS
        elif kind == 'model.failed' and budget_row:
            streak = budget_row['failure_count']
            exhausted = streak >= MAX_CONSECUTIVE_FAILURES
        else:
            streak = attempts + 1
            exhausted = attempts >= 2
        reasons = {'model.failed': 'transient', 'review.incomplete': 'incomplete', 'work.unfinished': 'unfinished'}
        if exhausted or kind not in reasons:
            if replan:
                self.handoffs.fail(turn_id, self.handoffs.origin(payload))
            elif (kind in (*reasons, 'model.step_limit', 'context_overflow')
                  or work['error'] in ('No new evidence after refocusing', PLAN_LIMIT_ERROR)):
                if not self.handoffs.issue(work, payload, kind or 'stalled'):
                    self.handoffs.fail(turn_id)
            elif self.db.execute("""SELECT 1 FROM execution_receipts
                    WHERE turn_id=? AND state='started'""", (turn_id,)).fetchone():
                self._set(turn_id, 'blocked', 'uncertain')
            elif self.db.execute("""SELECT 1 FROM events WHERE turn_id=? AND type='model.failed'
                    AND json_extract(payload,'$.generation')=?""", (turn_id, checkpoint['generation'])).fetchone():
                self.handoffs.fail(turn_id)
            else:
                self._set(turn_id, 'blocked', 'blocked')
            return
        delay = (2 ** max(1, streak)) * random.uniform(0.9, 1.1)
        delay = max(delay, self.runtime.pressure.wait_seconds())
        if payload.get('goal_close_confirmation') and not self.current(work, payload):
            self._set(turn_id, 'waiting_human', 'waiting_human', next_at=time.time() + delay)
        else:
            self._set(turn_id, 'retrying', reasons[kind], next_at=time.time() + delay)

    def consecutive_failures(self, turn_id):
        """A new instruction or a successful decision ends a run of failures."""
        rows = self.db.execute("""
            SELECT type, json_extract(payload, '$.transient') FROM events
            WHERE turn_id=? AND type IN ('model.failed','model.completed','turn.input_applied')
            ORDER BY seq DESC LIMIT 2
        """, (turn_id,)).fetchall()
        return len(rows) == 2 and all(kind == 'model.failed' and transient for kind, transient in rows)

    def _failure(self, work, checkpoint):
        kind = ('work.unfinished' if work['status'] == 'completed' else
                RETRY_EVENT_TYPES.get(work['error'], 'model.failed'))
        row = self.db.execute("""SELECT payload FROM events WHERE turn_id=? AND type=?
                                 ORDER BY seq DESC LIMIT 1""", (work['id'], kind)).fetchone()
        event = json.loads(row[0]) if row else {}
        if not event or (kind == 'model.failed' and not event.get('transient')):
            raise RetryRejected("Turn has no retryable model failure")
        if not checkpoint or event.get('generation') != checkpoint['generation']:
            raise RetryRejected("Latest failure belongs to an earlier turn generation")
        if self.db.execute("SELECT 1 FROM execution_receipts WHERE turn_id=? AND state='started'",
                           (work['id'],)).fetchone():
            raise RetryRejected("Prior tool outcome needs verification")
        return kind

    def request(self, role, turn_id, *, automatic=False):
        work = self.scheduled(turn_id)
        if work is None or work['role'] != role:
            raise RetryRejected("Scheduled turn not found", 404)
        if not automatic and work['status'] in ('recoverable', 'running', 'completed'):
            if self.db.execute("SELECT 1 FROM events WHERE turn_id=? AND type='model.retry_requested'",
                               (turn_id,)).fetchone():
                return work['status']
        unfinished = automatic and work['status'] == 'completed' and work['delivery_status'] == 'completed'
        if not unfinished and (work['status'] != 'failed' or work['delivery_status'] != 'failed'):
            raise RetryRejected("Turn cannot be retried in its current state")
        checkpoint = self.runtime.journal.checkpoint(turn_id)
        kind = self._failure(work, checkpoint)
        payload = json.loads(checkpoint['history'][0]['content'])
        if not self.current(work, payload) or (unfinished and not self._unfinished(work, payload)):
            raise RetryRejected("Work is no longer current")
        if self.db.execute("""SELECT 1 FROM turns WHERE role=? AND id!=?
                              AND status IN ('running','recoverable')""", (role, turn_id)).fetchone():
            raise RetryRejected("Another turn for this role is already active")
        extra_steps = 0
        if kind in ('model.step_limit', 'review.incomplete'):
            try:
                payload = self.collaboration.restore_conversation(
                    payload["delivery"], self.collaboration.auth.member(role), payload)
            except (TeamNotFound, CollaborationForbidden, CollaborationInvalid) as exc:
                raise RetryRejected("The original scope is no longer available") from exc
            scope = delivery_scope(payload)
            if not self.formal_work(turn_id, scope):
                granted = self.runtime.journal.granted_steps(turn_id)
                limit = decision_step_limit(self.runtime.max_steps, scope)
                extra_steps = min(self.runtime.max_steps, limit - (self.runtime.max_steps + granted))
                if extra_steps <= 0:
                    raise RetryRejected("Turn reached its total model step budget")
        plan = self.db.execute("SELECT * FROM work_recovery WHERE turn_id=?", (turn_id,)).fetchone()
        if plan and self.runtime.model_limits.paused(self.db, plan["source_id"]):
            raise RetryRejected("An operator decision is required for the goal budget")
        if plan and plan["state"] == "blocked" and plan["reason"] in ("handoff", "revision"):
            raise RetryRejected("The Lead is already coordinating this work")
        if automatic and (not plan or plan['state'] != 'retrying'
                          or plan['generation'] != checkpoint['generation'] or plan['next_at'] > time.time()):
            raise RetryRejected("Recovery is no longer scheduled")
        if (plan and plan['action_key'] and kind == 'model.failed'
                and not self.budgets.reserve_recovery(plan['action_key'], turn_id)):
            raise RetryRejected("Consecutive model failures require coordination", budget_exhausted=True)
        nudge = automatic and kind in ('work.unfinished', 'review.incomplete')
        self.db.execute("UPDATE turns SET status='recoverable', error=NULL WHERE id=?", (turn_id,))
        self.db.execute("""UPDATE message_deliveries SET status='running'
                           WHERE event_id=? AND session_id=? AND purpose=?""",
                        (work['event_id'], role, work['purpose']))
        if plan:
            self.db.execute("UPDATE work_recovery SET attempts=attempts+1 WHERE turn_id=?", (turn_id,))
            self._set(turn_id, 'running', 'nudged' if nudge else 'resuming')
        if nudge:
            self.runtime._event(turn_id, 'work.nudged', step=checkpoint['step'], generation=checkpoint['generation'])
        else:
            self.runtime._event(turn_id, 'model.retry_requested', extra_steps=extra_steps,
                                source='recovery' if automatic else 'operator')
        return 'recoverable'

    def _repair_proposals(self):
        # Normal notifications do not echo a proposal to its author. A proposer may
        # also be a required party, or the last confirmer responsible for dispatch.
        # Attach a missing decision to its existing delegation event and visible
        # assignment. No fake chat, automatic consent, or new proposal version.
        rows = self.db.execute("""SELECT v.data, g.source_message_id FROM delegation_versions v
            JOIN delegation_proposals p ON p.id=v.proposal_id AND p.current_version=v.version
            JOIN team_goals g ON g.id=p.goal_id AND g.status='active'
            WHERE json_extract(v.data,'$.status')='open'""").fetchall()
        for row in rows:
            p = json.loads(row['data'])
            missing = set(p['required_member_ids']) - set(p['confirmation_ids'])
            event = self.db.execute("""SELECT e.seq FROM delegation_events e
                JOIN collaboration_events c USING(seq)
                WHERE c.object_id=? AND c.team_id=? AND c.type LIKE 'proposal.%'
                AND json_extract(e.data,'$.version')=? ORDER BY e.seq DESC LIMIT 1""",
                (p['id'], p['team_id'], p['version'])).fetchone()
            if not event:
                continue
            for member in self.collaboration.teams.get(p['team_id'])['members']:
                if member['member_id'] not in (missing or {p['proposer_id']}):
                    continue
                session = member['session_id']
                actor = self.collaboration.auth.member(session)
                if not actor or not self.collaboration.delegation._can_read(p['team_id'], actor, p):
                    continue
                if self.db.execute("""SELECT 1 FROM message_deliveries d
                        WHERE d.session_id=? AND d.status IN ('pending','running')
                        UNION ALL SELECT 1 FROM work_recovery w WHERE w.session_id=?
                        AND json_extract(w.action_key,'$[1]')=? AND json_extract(w.action_key,'$[2]')=?
                        AND json_extract(w.action_key,'$[3]')=? LIMIT 1""",
                        (session, session, 'confirm' if missing else 'dispatch', p['id'], p['version'])).fetchone():
                    continue
                self.db.execute("""INSERT OR IGNORE INTO message_deliveries
                    (event_id, message_id, session_id, purpose) VALUES (?,?,?,'delegation.proposal')""",
                    (event[0], row['source_message_id'], session))

    def _refresh_plan(self, plan, *, rejected=False):
        """Keep the same retry and its due time through a transient close blocker."""
        turn_id = plan['turn_id']
        work = self.scheduled(turn_id)
        checkpoint = self.runtime.journal.checkpoint(turn_id)
        if work and checkpoint:
            payload = json.loads(checkpoint['history'][0]['content'])
            if payload.get('blocker'):
                row = self.handoffs.origin(payload)
                if row and row['outcome'] == 'failed' and self.db.execute("""
                        SELECT 1 FROM work_recovery WHERE turn_id=? AND state='blocked' AND reason='exhausted'
                    """, (row['turn_id'],)).fetchone():
                    return
            if self.current(work, payload):
                if not rejected:
                    if plan['state'] == 'waiting_human':
                        reason = 'unfinished' if work['status'] == 'completed' else 'transient'
                        self._set(turn_id, 'retrying', reason, next_at=plan['next_at'])
                    return
            elif (payload.get('goal_close_confirmation')
                  and self.current(work, payload, preserve_closure_budget=True)):
                if plan['state'] == 'retrying':
                    self._set(turn_id, 'waiting_human', 'waiting_human', next_at=plan['next_at'])
                return
        self._set(turn_id, 'finished', 'superseded')

    def check_exhaustion(self):
        if time.time() >= self.next_sweep:
            self.handoffs.expire()

    def maintain(self):
        now = time.time()
        if now >= self.next_heartbeat:
            self.next_heartbeat = now + 15
            for turn in list(self.runtime.active.values()):
                if turn.task and not turn.task.done():
                    self.db.execute("""UPDATE work_recovery SET lease_until=?
                        WHERE turn_id=? AND generation=? AND state='running'""",
                        (now + LEASE_SECONDS, turn.id, turn.generation))
        if now < self.next_sweep:
            return
        self.next_sweep = now + 10
        repair_waits(self.runtime)
        if self.runtime.git_approvals is not None:
            self.runtime.git_approvals.expire_obsolete()
        self._repair_proposals()
        self.collaboration.delegation.plan.repair()
        # Only one scheduler owns the SQLite runtime. A live coroutine always wins over
        # a delayed heartbeat. Re-open the same checkpoint, never a second turn.
        for row in self.db.execute("""SELECT w.turn_id, w.session_id FROM work_recovery w
                JOIN turns t ON t.id=w.turn_id
                WHERE w.lease_until<=? AND w.state='running' AND t.status='running'""", (now,)).fetchall():
            if row['session_id'] not in self.runtime.active:
                self.db.execute("UPDATE turns SET status='recoverable' WHERE id=?", (row['turn_id'],))
                self.runtime._event(row['turn_id'], 'work.lease_expired', occurred_at=iso(now))

        # A restart or a lost lease can interrupt the pause before the role yields.
        # Only release a model checkpoint. Unfinished tools still need reconciliation.
        for row in self.db.execute("""SELECT w.turn_id FROM goal_budget_pauses b
                JOIN work_recovery w ON w.source_id=b.source_id
                JOIN turns t ON t.id=w.turn_id
                JOIN execution_checkpoints c ON c.turn_id=w.turn_id
                WHERE b.decision IS NULL AND t.status='recoverable' AND c.phase='model'""").fetchall():
            self.continue_checkpoint(row['turn_id'], 'budget')

        repair_task_deliveries(self)
        self.handoffs.repair()
        # A scheduled retry keeps next_at when held by another work item's
        # question. Direct waits instead resume from the answer's own delivery.
        for plan in self.db.execute("""SELECT turn_id,state,next_at FROM work_recovery
                WHERE state IN ('retrying','blocked')
                   OR (state='waiting_human' AND next_at IS NOT NULL)""").fetchall():
            self._refresh_plan(plan)
        self.idle.repair()

    def pump(self):
        self.maintain()
        # Same write transaction as the scheduler claim, no sleeping coroutines.
        due = self.db.execute("""SELECT turn_id, session_id, state, next_at FROM work_recovery w
                WHERE state='retrying' AND next_at<=?
                  AND NOT EXISTS (SELECT 1 FROM goal_budget_pauses b
                                  WHERE b.source_id=w.source_id AND b.decision IS NULL)
                  AND NOT EXISTS (
                    SELECT 1 FROM turns t WHERE t.role=w.session_id AND t.status IN ('running','recoverable'))
                ORDER BY next_at LIMIT 16""", (time.time(),)).fetchall()
        for plan in due:
            turn_id, role = plan['turn_id'], plan['session_id']
            if role in self.runtime.active:
                continue
            try:
                self.request(role, turn_id, automatic=True)
            except RetryRejected as exc:
                if exc.budget_exhausted:
                    self.finished(turn_id, 'failed')
                else:
                    self._refresh_plan(plan, rejected=True)
            else:
                break
