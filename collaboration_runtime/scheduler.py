"""Claim persisted deliveries and launch role turns without holding DB locks.

All database work stays on the event-loop thread and uses the runtime's SQLite
connection. Model calls and tool execution are owned by Runtime after launch.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3

from .collaboration import CollaborationForbidden, CollaborationInvalid
from .teams import TeamNotFound
from .workspace import WorkspaceNotFound
from .sandbox import DockerSandbox
from .local_auth import OPERATOR_ID


logger = logging.getLogger(__name__)


def _delivery_guidance(payload, actor_id=None, sandbox=None):
    """Give short, event-specific suggestions without making acceptance decisions."""
    purpose = payload['delivery']['purpose']
    if purpose == 'goal.terminal':
        return {'activation': ('Use next_goal_activation to activate the earliest eligible queued goal. '
                               'Finish this notification after the tool receipt so the next delivery can run.')}
    if purpose == 'message.correction':
        return {'correction': ('Apply the verified change to the referenced work, then yield for the pending task. '
                               'Use the existing candidate and record any effect on its review.')}
    if purpose == 'task.model_unavailable':
        return {'recovery': ('Check the failure reason in the notice and the current task status. '
                             'Coordinate an operator retry from the saved checkpoint if the work is still needed, '
                             'or use the normal task revision process to agree on a different owner or reviewer. '
                             'Keep the published versions and prior tool receipts.')}
    if purpose == 'task.submitted':
        request = payload.get('review_request')
        if not request:
            return {'notice': ('This is a submission update. Let the designated reviewer decide. Continue only '
                               'independent work that needs this update.')}
        submission = request['submission']
        return {'review': {
            'tool': 'review_result',
            'arguments': {'task_id': submission['task_id'], 'expected_revision': submission['task_revision'],
                          'submission_id': submission['id']},
            'guidance': ('Start with review_request.packet when present and the submitted versions. Check each numbered criterion once. '
                         'Verify submitter claims. Reuse evidence only for the same inputs and versions. On resubmission, '
                         'start with the listed rechecks and check any other criterion affected by changed files. '
                         'Independently reconcile computed claims with their source figures and assumptions. If evidence '
                         'is still missing after a targeted check, record the gap, expected correction and recheck items. '
                         'Call review_result with one evidenced finding per criterion before optional work.'),
        }}
    if purpose == 'message' and payload.get('message', {}).get('kind') == 'assignment':
        environment = ''
        if isinstance(sandbox, DockerSandbox):
            if sandbox.image == 'collaboration-sandbox:local':
                environment = ('The supplied Dockerfile for the default image uses Python 3.12 slim; '
                               'Docker execution has network disabled. Verify needed tools in the actual image. ')
            else:
                environment = ('The configured Docker image may have different tools; verify their availability. '
                               'Docker execution has network disabled. ')
        return {'assignment': ('Register the goal and map the original request, required deliverables and source '
                               'restrictions into task terms. If a time budget or stage target is supplied in the '
                               'request or assignment_guidance, carry it into relevant task terms as a soft target, '
                               'not a host-enforced deadline, and prioritize formal first review. Register the main '
                               'task and prepare required companion outputs alongside it; align dependencies, '
                               'output_grants and evidence_versions using check_task_handoff. ' + environment)}
    if purpose == 'delegation.proposal':
        if action := payload.get('proposal_action'):
            return {'proposal': (f'All parties confirmed the current open version. Call {action} '
                                 'with this proposal and exact version; yield the turn when waiting on others.')}
        return {'proposal': ('This turn is for deciding on the proposal. If the terms are clear, confirm the exact '
                             'version and yield unless the receipt asks you to register it. Wait for the formal task '
                             'delivery to start work.')}
    if purpose in ('task.assigned', 'task.ready', 'task.updated', 'task.returned'):
        task = payload.get('task', {})
        if actor_id is not None and task.get('terms', {}).get('owner_id') == actor_id:
            return {'delivery': ('Choose a representative acceptance check for the smallest reviewable version. '
                                 'Use any time budget or stage target in the task terms as soft guidance; prioritize '
                                 'formal first review and coordinate required companion work and dependencies. '
                                 'Report a missing input to its dispatcher once and continue independent work. '
                                 'For a companion output, draft early and use check_task_handoff to confirm '
                                 'approved evidence_versions before submitting. Reuse existing QA receipts for '
                                 'the exact version when preparing a guide or release. '
                                 'If outside data is forbidden, use provided inputs only and do not retrieve sources. '
                                 'When external research is allowed, draft from available evidence. Include the '
                                 'source URL, publication or retrieval date and relevant excerpts in a reviewable '
                                 'evidence note for claims that need verification. Start the main draft after a few '
                                 'focused searches. Mark unsourced claims as gaps and continue targeted checks. '
                                 'When the representative check passes, '
                                 'publish the exact result and evidence to the required readers and call submit_result '
                                 'for this task and revision before running optional checks or polishing. '
                                 'When the requester asked for a visible draft, use share_with_operator when publishing '
                                 'or preview_version_ids when submitting. Choose only the files intended for the requester. '
                                 'Disclose any remaining acceptance gaps and yield to the reviewer.')}
    if purpose == 'task.approved' and payload.get('goal_close_ready'):
        return {'closure': ('Use get_goal.close_preview; if still ready, call close_goal with its confirmation. '
                            'Yield the turn while waiting on others.')}
    return None


def _add_assignment_guidance(payload, actor, collaboration):
    """Attach original operator guidance only to authorized task participants."""
    task = payload.get('task') or {}
    terms = task.get('terms') or {}
    purpose = payload['delivery']['purpose']
    eligible = (purpose in ('task.assigned', 'task.ready', 'task.updated', 'task.returned')
                and actor.id == terms.get('owner_id')) or (
                    purpose == 'task.submitted' and payload.get('review_request')
                    and actor.id == terms.get('reviewer_id'))
    source = task.get('source_message_id')
    if not eligible or not source or 'assignment_guidance' in payload:
        return
    try:
        message = collaboration.get_message(actor.team_id, actor, source)
    except (TeamNotFound, CollaborationForbidden):
        return
    if message['kind'] != 'assignment' or message['sender_id'] != OPERATOR_ID:
        return
    row = collaboration.db.execute('SELECT guidance FROM assignment_guidance WHERE message_id = ?', (source,)).fetchone()
    if row is not None:
        payload['assignment_guidance'] = row['guidance']


class DeliveryScheduler:
    def __init__(self, runtime, collaboration, workspace, *, max_parallel=4):
        if type(max_parallel) is not int or max_parallel < 1:
            raise ValueError('max_parallel must be a positive integer')
        self.runtime = runtime
        self.collaboration = collaboration
        self.workspace = workspace
        self.db = runtime.db
        self.max_parallel = max_parallel
        self.assistant_first = False

    def _claim_one(self):
        """Claim one eligible record; no asynchronous work runs in transaction."""
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            candidates = self.db.execute('''
                WITH waiting AS (
                    SELECT t.role, json_extract(e.payload, '$.queued_through') AS queued_through,
                           json_extract(e.payload, '$.event_id') AS target_event, ym.kind AS yielded_kind
                    FROM turns t JOIN events e ON e.turn_id = t.id
                    JOIN scheduled_turns ys ON ys.turn_id = t.id
                    JOIN message_deliveries yd USING (event_id, session_id, purpose)
                    JOIN team_messages ym ON ym.id = yd.message_id
                    WHERE t.status = 'yielded' AND e.type = 'turn.delivery_yielded'
                )
                SELECT d.event_id, d.message_id, d.session_id, d.purpose, d.status,
                       m.team_id, s.turn_id
                FROM message_deliveries d
                JOIN team_messages m ON m.id = d.message_id
                LEFT JOIN scheduled_turns s ON s.event_id = d.event_id
                    AND s.session_id = d.session_id AND s.purpose = d.purpose
                LEFT JOIN turns t ON t.id = s.turn_id
                LEFT JOIN waiting w ON w.role = d.session_id
                WHERE ((t.status IN ('recoverable', 'yielded') AND d.status = 'running')
                       OR (s.turn_id IS NULL AND d.status = 'pending'))
                  AND NOT EXISTS (
                      SELECT 1 FROM turns live WHERE live.role = d.session_id
                      AND live.status IN ('running', 'recoverable')
                      AND (s.turn_id IS NULL OR live.id != s.turn_id)
                  )
                ORDER BY CASE WHEN t.status = 'recoverable' THEN 0
                              WHEN d.purpose = 'task.delivery_requested' AND (w.queued_through IS NULL
                                   OR d.event_id <= w.queued_through) THEN 1
                              WHEN w.yielded_kind = 'assignment' AND s.turn_id IS NULL AND d.event_id = w.target_event THEN 1
                              WHEN t.status = 'yielded' THEN 4
                              WHEN m.kind = 'assignment' THEN 1
                              WHEN s.turn_id IS NULL AND d.event_id > w.queued_through
                               AND m.kind <> 'supplement'
                               AND d.purpose NOT IN ('clarification.resume', 'clarification.correction') THEN 5
                              WHEN m.kind = 'supplement' OR d.purpose IN (
                                  'task.submitted', 'task.approved', 'message.correction',
                                  'clarification.resume', 'clarification.correction') THEN 2
                              WHEN d.purpose IN ('task.assigned', 'task.updated', 'task.ready', 'task.returned') THEN 3
                              ELSE 5 END, d.event_id
            ''').fetchall()
            for row in candidates:
                delivery = dict(row)
                session = delivery['session_id']
                if session in self.runtime.active:
                    continue
                fork_message_id = None
                principal = None
                try:
                    fork_message_id = self.collaboration.fork_message_for_delivery(delivery)
                    principal = self.collaboration.auth.member(session)
                    if principal is None or principal.team_id != delivery['team_id']:
                        raise WorkspaceNotFound('Delivery identity unavailable')
                    actor = self.workspace.actor(session)
                    if actor.team_id != delivery['team_id']:
                        raise WorkspaceNotFound('Workspace identity unavailable')
                    version_ids = None
                    confirming = delivery["turn_id"] is not None and self.runtime.journal.confirming_goal(delivery["turn_id"])
                    if fork_message_id is not None and not confirming:
                        version_ids = self.runtime.fork_messages.authorize_message(session, fork_message_id)
                    if delivery['turn_id'] is not None:
                        self.collaboration.get_message(delivery['team_id'], principal, delivery['message_id'])
                        self.runtime.reopen_turn(delivery['turn_id'])
                        turn_id = delivery['turn_id']
                    else:
                        payload = self.collaboration.execution_input(delivery, principal)
                        review_delivery = delivery['purpose'] == 'task.submitted' or 'review_delivery_message_id' in payload
                        review_notice = review_delivery and not payload.get('review_request')
                        stale_return = delivery['purpose'] == 'task.returned' and not payload.get('current_return')
                        stale_assignment = False
                        if delivery['purpose'] in ('task.assigned', 'task.updated', 'task.ready'):
                            row = self.db.execute(
                                'SELECT event_id FROM delegation_notifications WHERE message_id = ?',
                                (delivery['message_id'],)).fetchone()
                            if row is not None:
                                _, recorded = self.collaboration.delegation._event_record(delivery['team_id'], row['event_id'])
                                if recorded is not None:
                                    current = self.collaboration.delegation._task(delivery['team_id'], recorded['id'])
                                    stale_assignment = (recorded['revision'] != current['revision']
                                                        or principal.id != current['terms']['owner_id'])
                        if review_notice or stale_return or stale_assignment:
                            # Preserve the visible message but consume FYI and stale updates
                            # without launching a model turn.
                            self.db.execute("""UPDATE message_deliveries SET status = 'completed'
                                WHERE event_id = ? AND session_id = ? AND purpose = ? AND status = 'pending'""",
                                (delivery['event_id'], session, delivery['purpose']))
                            continue
                        if delivery['purpose'] == 'goal.terminal':
                            activation = self.collaboration.goal_lifecycle.next_eligible_queued_goal(delivery['team_id'])
                            if activation is None:
                                self.db.execute("""
                                    UPDATE message_deliveries SET status = 'completed'
                                    WHERE event_id = ? AND session_id = ? AND purpose = ? AND status = 'pending'
                                """, (delivery['event_id'], session, delivery['purpose']))
                                continue
                            payload['next_goal_activation'] = activation
                        if version_ids is not None:
                            self.runtime.fork_messages.add_delivery_versions(payload, fork_message_id, version_ids)
                        _add_assignment_guidance(payload, principal, self.collaboration)
                        guidance = _delivery_guidance(payload, principal.id, self.runtime.sandbox)
                        if guidance is not None:
                            payload['platform_guidance'] = guidance
                        text = json.dumps(payload, ensure_ascii=False)
                        turn_id = self.runtime.create_turn(session, text)
                        self.db.execute('''INSERT INTO scheduled_turns(turn_id, event_id, session_id, purpose)
                                           VALUES (?, ?, ?, ?)''',
                                        (turn_id, delivery['event_id'], session, delivery['purpose']))
                        self.db.execute('''UPDATE message_deliveries SET status = 'running'
                                           WHERE event_id = ? AND session_id = ? AND purpose = ?
                                             AND status = 'pending' ''',
                                        (delivery['event_id'], session, delivery['purpose']))
                        if delivery['purpose'] == 'task.delivery_requested':
                            self.collaboration.delivery_requests.started(delivery['message_id'], principal.team_id)
                    return session, turn_id, actor.prompt, actor.workspace_id
                except (TeamNotFound, WorkspaceNotFound, CollaborationForbidden, CollaborationInvalid) as exc:
                    # These failures cannot be resolved by retrying the same work.
                    logger.warning('Invalid delivery %s: %s', delivery['event_id'], type(exc).__name__)
                    self.db.execute('''UPDATE message_deliveries SET status = 'failed'
                                       WHERE event_id = ? AND session_id = ? AND purpose = ?''',
                                    (delivery['event_id'], session, delivery['purpose']))
                    if delivery['purpose'] == 'task.delivery_requested' and principal is not None:
                        try:
                            self.collaboration.delivery_requests.finish(delivery['message_id'], principal, reason=str(exc))
                        except (TeamNotFound, CollaborationForbidden):
                            pass
                    if delivery['turn_id'] is not None:
                        if fork_message_id is not None:
                            self.runtime._write_finish(delivery['turn_id'], 'interrupted', error='Fork delivery scope ended')
                        else:
                            self.db.execute("UPDATE turns SET status = 'interrupted', error = ? WHERE id = ? AND status IN ('recoverable', 'yielded')",
                                            ('Delivery identity or input unavailable', delivery['turn_id']))
            return None

    def _claim_assistant(self):
        if self.runtime.forks is None:
            return None
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            rows = self.db.execute("""
                SELECT j.*, t.status AS turn_status FROM assistant_jobs j LEFT JOIN turns t ON t.id = j.turn_id
                WHERE (j.status = 'pending' OR (j.status = 'running' AND t.status = 'recoverable'))
                  AND NOT EXISTS (
                      SELECT 1 FROM turns live WHERE live.role = j.session_id
                      AND live.status IN ('running', 'recoverable') AND (j.turn_id IS NULL OR live.id != j.turn_id)
                  )
                ORDER BY j.turn_id IS NULL, j.job_id
            """).fetchall()
            for row in rows:
                session = row["session_id"]
                if session in self.runtime.active:
                    continue
                try:
                    actor = self.workspace.actor(session)
                    self.runtime.fork_messages.authorize_job(session, row["input"])
                except WorkspaceNotFound:
                    self.db.execute("UPDATE assistant_jobs SET status = 'cancelled' WHERE job_id = ?", (row["job_id"],))
                    if row["turn_id"]:
                        self.runtime._write_finish(row["turn_id"], "interrupted", error="Assistant scope ended")
                    continue
                if row["turn_id"]:
                    turn_id = row["turn_id"]
                    self.runtime.reopen_turn(turn_id)
                else:
                    turn_id = self.runtime.create_turn(session, row["input"])
                    self.db.execute("UPDATE assistant_jobs SET status = 'running', turn_id = ? WHERE job_id = ?",
                                    (turn_id, row["job_id"]))
                return session, turn_id, actor.prompt, actor.workspace_id
        return None

    async def run(self):
        """Poll until cancelled or runtime shutdown; independent sessions can run together."""
        while not self.runtime.closing:
            try:
                if self.collaboration.goal_lifecycle is not None:
                    self.collaboration.goal_lifecycle.expire_due_goals()
                while (not self.runtime.closing and len(self.runtime.active) < self.max_parallel
                       and getattr(self.runtime.model, "paused_reason", None) is None):
                    claimed = ((self._claim_assistant() or self._claim_one()) if self.assistant_first
                               else (self._claim_one() or self._claim_assistant()))
                    self.assistant_first = not self.assistant_first
                    if claimed is None:
                        break
                    session, turn_id, prompt, workspace_id = claimed
                    try:
                        self.runtime.launch(session, turn_id, prompt, workspace_id)
                    except Exception:
                        # A committed claim must not be left silently running if launch fails.
                        logger.exception('Could not launch scheduled turn %s', turn_id)
                        with self.db:
                            self.db.execute("UPDATE turns SET status = 'recoverable', error = ? WHERE id = ? AND status = 'running'",
                                            ('Scheduler could not launch turn', turn_id))
                        break
            except sqlite3.Error:
                logger.exception('Unable to claim delivery; will retry')
            await asyncio.sleep(0.08)
