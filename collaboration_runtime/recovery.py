"""Durable recovery for authoritative deliveries. All writes use the caller's transaction."""
from __future__ import annotations

import json
import random
import time

from .collaboration import CollaborationForbidden, CollaborationInvalid
from .progress import OWNER_DELIVERIES, hard_limit, stage
from .teams import TeamNotFound
from .waits import repair_waits
from .workflow import iso
from .work_scan import repair_task_deliveries


STEP_LIMIT_ERROR = "Turn exceeded its model step limit"
REVIEW_INCOMPLETE_ERROR = "Review ended without a formal decision"
RETRY_EVENT_TYPES = {STEP_LIMIT_ERROR: "model.step_limit", REVIEW_INCOMPLETE_ERROR: "review.incomplete"}
READY_TO_SUBMIT = {"assigned", "ready", "returned"}
LEASE_SECONDS = 45


class RetryRejected(Exception):
    def __init__(self, detail, status=409):
        super().__init__(detail)
        self.status = status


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

    def current(self, work, payload, *, preserve_closure_budget=False):
        """Check durable facts again after waiting, including for a manual retry."""
        actor = self.collaboration.auth.member(work['role'])
        if not actor or actor.team_id != work['team_id']:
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
                    return self._replan_current(live, actor)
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
                if live['version'] != proposal['version'] or live['status'] != 'open':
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
        self.runtime._event(turn_id, "work.transition", state=state, reason=reason,
                            occurred_at=iso(now), next_attempt_at=iso(next_at))

    def retire_obsolete(self, turn_id, payload=None):
        work = self.scheduled(turn_id)
        if not work or self.runtime.journal.confirming_goal(turn_id):
            return False
        if payload is None:
            if work['purpose'] not in (*OWNER_DELIVERIES, 'task.submitted', 'task.approved',
                                       'delegation.proposal', 'clarification.resume', 'git.result', 'task.needs_recheck',
                                       'task.replan', 'goal.close_ready'):
                return False
            payload = json.loads(self.runtime.journal.checkpoint(turn_id)['history'][0]['content'])
        purpose = payload.get('work_purpose', work['purpose'])
        if purpose not in (*OWNER_DELIVERIES, 'task.submitted', 'delegation.proposal', 'task.approved',
                           'task.needs_recheck', 'task.replan', 'goal.close_ready'):
            return False
        if self.current(work, payload):
            return False
        self.runtime._event(turn_id, 'work.obsolete', occurred_at=iso(time.time()))
        unknown = self.db.execute("SELECT 1 FROM execution_receipts WHERE turn_id=? AND state='started'",
                                  (turn_id,)).fetchone()
        if unknown:
            self.runtime._write_finish(turn_id, 'needs_reconciliation', error='Prior tool outcome needs verification')
        else:
            self.runtime._write_finish(turn_id, 'completed', reply='The earlier work is no longer current.')
        return True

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

    def _replan_current(self, task, actor):
        if actor.id != self.collaboration.teams.get(actor.team_id)['lead_member_id']:
            return False
        rows = self.db.execute("""SELECT turn_id FROM work_recovery WHERE state='blocked'
            AND json_extract(action_key, '$[1]') IN ('owner','review','recheck')
            AND json_extract(action_key, '$[2]')=? AND json_extract(action_key, '$[3]')=?""",
            (task['id'], task['revision'])).fetchall()
        for (turn_id,) in rows:
            work = self.scheduled(turn_id)
            if work:
                checkpoint = self.runtime.journal.checkpoint(turn_id)
                if self.current(work, json.loads(checkpoint['history'][0]['content'])):
                    return True
        return False

    def _intent(self, delivery, payload, actor):
        """Return a durable action key, None for ordinary messages, or False for obsolete notices."""
        purpose = payload.get('work_purpose', delivery['purpose'])
        task = payload.get('task')
        proposal = payload.get('proposal')
        if activation := payload.get('next_goal_activation'):
            return ['activate', activation['goal_id'], activation['expected_revision']]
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
            return ['replan', task['id'], task['revision']]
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
            if live['version'] != proposal['version'] or live['status'] in ('registered', 'superseded'):
                return False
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

    def prepare(self, delivery, payload, actor):
        intent = self._intent(delivery, payload, actor)
        if intent:
            key = json.dumps([actor.session_id, *intent], separators=(',', ':'))
            if not self.db.execute("""SELECT 1 FROM work_recovery WHERE action_key=?
                    AND state IN ('running','queued','retrying','blocked','waiting_human','waiting_approval')""",
                    (key,)).fetchone():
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

    def claim(self, key, turn_id, payload):
        if not key:
            return
        work = self.scheduled(turn_id)
        source = self._source(work, payload)
        if not source:
            return
        now = time.time()
        # A continuation has a fresh delivery ID, not a fresh allowance. The
        # absolute step also scopes new evidence to the current checkpoint window.
        prior_step, attempts = self.db.execute("""
            SELECT COALESCE(MAX(c.step),0), COALESCE(MAX(r.attempts),0) FROM work_recovery r
            JOIN execution_checkpoints c USING(turn_id) WHERE r.action_key=?""", (key,)).fetchone()
        if prior_step:
            self.db.execute("UPDATE execution_checkpoints SET step=MAX(step,?) WHERE turn_id=?", (prior_step, turn_id))
        self.db.execute("""INSERT INTO work_recovery
            (turn_id, source_id, session_id, generation, attempts, state, reason, updated_at, action_key, lease_until)
            VALUES (?,?,?,1,?,'running','started',?,?,?)""",
            (turn_id, source, work['role'], attempts, now, key, now + LEASE_SECONDS))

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
                           updated_at=? WHERE turn_id=? AND state IN ('running', 'queued')""",
                        (generation, time.time() + LEASE_SECONDS, time.time(), turn_id))

    def _unfinished(self, work, payload):
        if not self.current(work, payload, preserve_closure_budget=True):
            return False
        purpose = payload.get('work_purpose', work['purpose'])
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

    def finished(self, turn_id, status):
        if status == 'recoverable':
            return
        if self.db.execute("""SELECT 1 FROM scheduled_turns WHERE turn_id=? AND purpose IN
                ('clarification.resume','clarification.correction','message.correction')""", (turn_id,)).fetchone():
            self.next_sweep = 0
        prior = self.db.execute("SELECT * FROM work_recovery WHERE turn_id=?", (turn_id,)).fetchone()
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
        if status == 'completed':
            if not self._unfinished(work, payload):
                self._set(turn_id, 'finished', 'finished')
                return
            kind = 'work.unfinished'
            self.runtime._event(turn_id, kind, generation=checkpoint['generation'])
        elif status != 'failed' or not self.current(work, payload, preserve_closure_budget=True):
            self._set(turn_id, 'finished', 'superseded')
            return
        else:
            try:
                kind = self._failure(work, checkpoint)
            except RetryRejected:
                kind = None
        attempts = prior['attempts'] if prior else 0
        reasons = {'model.failed': 'transient', 'review.incomplete': 'incomplete', 'work.unfinished': 'unfinished'}
        if attempts >= 2 or kind not in reasons:
            self._set(turn_id, 'blocked', 'blocked')
            if (kind in ('model.step_limit', 'review.incomplete', 'work.unfinished')
                    or work['error'] == 'No new evidence after refocusing'):
                self._replan(work, payload)
            return
        delay = (2 ** (1 + attempts)) * random.uniform(0.9, 1.1)
        delay = max(delay, self.runtime.pressure.wait_seconds())
        if payload.get('goal_close_confirmation') and not self.current(work, payload):
            self._set(turn_id, 'waiting_human', 'waiting_human', next_at=time.time() + delay)
        else:
            self._set(turn_id, 'retrying', reasons[kind], next_at=time.time() + delay)

    def _replan(self, work, payload):
        """Give one authorized Lead a chance to adjust a stalled task. Never ask the user to retry."""
        task = payload.get('task')
        if not task or stage(payload) not in {'owner', 'review'}:
            return
        team = self.collaboration.teams.get(work['team_id'])
        lead = next((m for m in team['members'] if m['member_id'] == team['lead_member_id']), None)
        if not lead or lead['session_id'] == work['role']:
            return
        recipient = self.collaboration.auth.member(lead['session_id'])
        actor = self.collaboration.auth.member(work['role'])
        delegation = self.collaboration.delegation
        live = delegation._task(work['team_id'], task['id'])
        if not recipient or not actor or not delegation._can_read(work['team_id'], recipient, live):
            return
        if self.db.execute("""SELECT 1 FROM delegation_events e JOIN collaboration_events c USING(seq)
                WHERE c.type='task.replan' AND c.object_id=? AND json_extract(e.data,'$.revision')=?""",
                (task['id'], task['revision'])).fetchone():
            return
        event = delegation.results._event(live, delegation.results.status(live), 'task.replan')
        delegation._notify(work['team_id'], actor, event, recipient=recipient.id, targets=[recipient.session_id],
                           text="当前工作暂时没有新进展，请核对现有成果，按验收条件重排剩余任务。",
                           mentions=[], purpose='task.replan')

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
            granted = self.runtime.journal.granted_steps(turn_id)
            limit = hard_limit(self.runtime.max_steps, stage(payload))
            extra_steps = min(self.runtime.max_steps, limit - (self.runtime.max_steps + granted))
            if extra_steps <= 0:
                raise RetryRejected("Turn reached its total model step budget")
        plan = self.db.execute("SELECT * FROM work_recovery WHERE turn_id=?", (turn_id,)).fetchone()
        if automatic and (not plan or plan['state'] != 'retrying' or plan['attempts'] >= 2
                          or plan['generation'] != checkpoint['generation'] or plan['next_at'] > time.time()):
            raise RetryRejected("Recovery is no longer scheduled")
        self.db.execute("UPDATE turns SET status='recoverable', error=NULL WHERE id=?", (turn_id,))
        self.db.execute("""UPDATE message_deliveries SET status='running'
                           WHERE event_id=? AND session_id=? AND purpose=?""",
                        (work['event_id'], role, work['purpose']))
        if plan:
            self.db.execute("UPDATE work_recovery SET attempts=attempts+1 WHERE turn_id=?", (turn_id,))
            self._set(turn_id, 'running', 'resuming')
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
        # Only one scheduler owns the SQLite runtime. A live coroutine always wins over
        # a delayed heartbeat. Re-open the same checkpoint, never a second turn.
        for row in self.db.execute("""SELECT w.turn_id, w.session_id FROM work_recovery w
                JOIN turns t ON t.id=w.turn_id
                WHERE w.lease_until<=? AND w.state='running' AND t.status='running'""", (now,)).fetchall():
            if row['session_id'] not in self.runtime.active:
                self.db.execute("UPDATE turns SET status='recoverable' WHERE id=?", (row['turn_id'],))
                self.runtime._event(row['turn_id'], 'work.lease_expired', occurred_at=iso(now))

        repair_task_deliveries(self)
        # A scheduled retry keeps next_at when held by another work item's
        # question. Direct waits instead resume from the answer's own delivery.
        for plan in self.db.execute("""SELECT turn_id,state,next_at FROM work_recovery
                WHERE state IN ('retrying','blocked')
                   OR (state='waiting_human' AND next_at IS NOT NULL)""").fetchall():
            self._refresh_plan(plan)

    def pump(self):
        self.maintain()
        # Same write transaction as the scheduler claim, no sleeping coroutines.
        due = self.db.execute("""SELECT turn_id, session_id, state, next_at FROM work_recovery w
                WHERE state='retrying' AND next_at<=? AND NOT EXISTS (
                    SELECT 1 FROM turns t WHERE t.role=w.session_id AND t.status IN ('running','recoverable'))
                ORDER BY next_at LIMIT 16""", (time.time(),)).fetchall()
        for plan in due:
            turn_id, role = plan['turn_id'], plan['session_id']
            if role in self.runtime.active:
                continue
            try:
                self.request(role, turn_id, automatic=True)
            except RetryRejected:
                self._refresh_plan(plan, rejected=True)
            else:
                break
