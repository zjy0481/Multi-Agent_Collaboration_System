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
from .recovery import PLAN_LIMIT_ERROR
from .teams import TeamNotFound
from .workspace import WorkspaceNotFound
from .sandbox import DockerSandbox
from .local_auth import OPERATOR_ID


logger = logging.getLogger(__name__)
_RESELECT = object()
_RESPONSE_PURPOSES = frozenset({
    'clarification.resume', 'clarification.correction', 'message.correction', 'git.result',
    'task.replan', 'goal.terminal', 'goal.close_ready', 'task.approved',
})
_USER_RESPONSE_KINDS = frozenset({'chat', 'nudge'})


def _is_response_delivery(purpose, sender_id=None, kind=None):
    return purpose in _RESPONSE_PURPOSES or (
        purpose == 'message' and sender_id == OPERATOR_ID and kind in _USER_RESPONSE_KINDS
    )


def _execution_environment(sandbox):
    if not isinstance(sandbox, DockerSandbox):
        return ''
    image = ('The supplied Dockerfile for the default image uses Python 3.12 slim. '
             if sandbox.image == 'collaboration-sandbox:local' else
             'The configured Docker image may have different tools. ')
    return (image + 'Docker execution has network disabled. Use /workspace for lasting files. '
            'Check additional tools only when needed and do not repeat successful environment probes. ')


def _delivery_guidance(payload, actor_id=None, sandbox=None):
    """Give short, event-specific suggestions without making acceptance decisions."""
    purpose = payload.get('work_purpose', payload['delivery']['purpose'])
    browser = ''
    if isinstance(sandbox, DockerSandbox) and sandbox.browser_image:
        browser = (' For a required UI flow use browser=true on run_validation or verify_package, '
                   'with Python Playwright, /usr/bin/chromium, HOME and TMPDIR set to /scratch, '
                   'and --no-sandbox --single-process --no-zygote --disable-gpu --disable-dev-shm-usage. '
                   'Drive the controls and assert outcomes.')
    if payload.get('assignment_observer'):
        return {'notice': 'The Lead registers the assignment. Read the brief and wait for formal delegation.'}
    if payload.get("private_chat"):
        return {"reply": "Reply here in this conversation. Check current status first; never relay private details."}
    if purpose == 'goal.plan':
        if 'idle_tasks' in payload.get('plan_action', {}):
            return {"plan": ("This active goal has no scheduled work. Inspect get_goal and idle_tasks. "
                             "For waiting dependencies use check_task_handoff to compare actual paths and access. "
                             "Coordinate the smallest formal repair with create_proposal or plan_delivery. "
                             "Preserve acceptance and permissions. Ask the user only for a real blocker.")}
        if payload.get("plan_action", {}).get("needs_handoff"):
            return {"plan": ("No initial offer remains open and no task was registered. Review the earlier "
                             "response and arrange a different scope or owner with create_proposal or plan_delivery. "
                             "A progress message alone does not assign work.")}
        return {"plan": ("Use get_goal to check the plan. For repair_keys replace just rejected or inaccessible "
                         "keys using plan_delivery, correcting access or assignments and keeping dependencies. "
                         "When all required tasks are registered, merge plan_action.required_deliveries with "
                         "the existing agreement using update_goal_acceptance. Preserve version requirements.")}
    if purpose == 'goal.active':
        return {'activation': ('This queued goal is now active. Read the original assignment and use get_goal. '
                               'Continue with formal proposals, required deliveries and acceptance.')}
    if purpose == 'goal.terminal':
        return {'activation': ('Use next_goal_activation to activate the earliest eligible queued goal. '
                               'Finish this notification after the tool receipt so the next delivery can run.')}
    if purpose == 'message.correction':
        return {'correction': ('Apply the verified change to the referenced work, then yield for the pending task. '
                               'Use the existing candidate and record any effect on its review.')}
    if purpose == 'task.needs_recheck' and payload.get('recheck'):
        return {'recheck': {
            'return_submission': 'Check get_current_work. Upstream inputs changed. Use review_result to return '
                                 'the current submission with findings and recheck items. Approval is unavailable.',
            'replace_result': (_execution_environment(sandbox) +
                               'Use get_current_work and update the returned draft against current inputs. '
                               'Verify the replacement, then use prepare_delivery and submit_with_evidence.' + browser),
            'revise_task': 'Use check_task_handoff to inspect the change. Propose a revision against the '
                           'current terms. Wait for the required confirmations before updating the task.',
        }[payload['recheck']['action']]}
    if purpose == 'task.replan':
        submission = ''
        if payload.get('task', {}).get('terms', {}).get('verification') == 'tests':
            submission = (' For the test owner, reuse passing receipts and direct submission via '
                          'submit_with_evidence with verification_receipt_ids and evidence_versions for '
                          'tested dependencies. Reviewers use review_result.')
        return {'replan': ('Check the blocker and current assignment. If can_resume, call resume_work with '
                           'next_step to continue from the checkpoint. Additional guidance is optional: '
                           'completed, expected_result, verification and deferred. Preserve all criteria. '
                           'For changed terms propose a revision of this exact task with normal confirmations. '
                           'A progress message alone does not resume work. Do not authorize on behalf of others.'
                           + submission)}
    if payload.get('acceptance_needed'):
        return {'acceptance': ('Use get_goal to check all required outputs and update_goal_acceptance for the '
                               'original assignment. Close only when the complete current scope has passed review.')}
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
                         'Use record_review_progress for partial findings. Review the current criteria, leaving '
                         'broader regression coverage to any separate QA task. Preserve all required checks. '
                         'Verify submitter claims. Reuse evidence only for the same inputs and versions. On resubmission, '
                         'start with the listed rechecks and check any other criterion affected by changed files. '
                         'Independently reconcile computed claims with their source figures and assumptions. If evidence '
                         'is still missing after a targeted check, record the gap, expected correction and recheck items. '
                         'For executable checks use run_validation on pinned versions or verify_package on the ZIP. '
                         'Inspect exit codes, assertion results, and actual coverage. '
                         'Call review_result with one evidenced finding per criterion before optional work.' + browser),
        }}
    if purpose == 'message' and payload.get('message', {}).get('kind') == 'assignment':
        environment = _execution_environment(sandbox)
        return {'assignment': ('Register the goal and map the original request, required deliverables and source '
                               'restrictions into task terms. If a time budget or stage target is supplied in the '
                               'request or assignment_guidance, carry it into relevant task terms as a soft target, '
                               'not a host-enforced deadline, and prioritize formal first review. Register the main '
                               'task and required companion outputs. For multi-step goals prefer plan_delivery with '
                               'all steps, including testing and any requested release. Use verification=tests for formal QA, '
                               'depends_on for planned keys. Do not duplicate the resulting proposals. Align dependencies, '
                               'output_grants and evidence_versions using check_task_handoff. Set update_goal_acceptance '
                               'for all required deliveries. Never ask the user to resume or retry. ' + environment + browser)}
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
            verification = ''
            submit = 'submit_with_evidence with verification_receipt_ids or submit_result'
            if task['terms'].get('verification') == 'tests':
                verification = ('Start from current_work.inputs and test_receipts. Use run_validation inputs with '
                                'version_id alone to preserve source paths. Run missing acceptance checks first. '
                                'Read source for specific gaps or failures. After passing, check exports and '
                                'published_versions to finish missing deliverables. ')
                submit = 'submit_with_evidence with verification_receipt_ids and any tested dependency evidence_versions'
                if browser:
                    browser += (' For required screenshots, write /scratch/qa/page.png and set run_validation '
                                'exports=["qa/page.png"]. Publish saved or reused paths, never print image bytes.')
            return {'delivery': (_execution_environment(sandbox) + verification +
                                 'Use get_current_work for the active revision, authorized inputs and next action. '
                                 'For code, start with one verifiable change and a focused test. '
                                 'Reuse existing receipts and extend the result incrementally. '
                                 'For verification=tests run nonempty assertions against the exact approved '
                                 'dependencies and use submit_with_evidence with receipts and evidence_versions. '
                                 'Use apply_patch for small edits. Choose a representative acceptance check for the '
                                 'smallest reviewable version. '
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
                                 'When ready, publish the exact result and evidence to required readers. For executable '
                                 'checks, use run_validation '
                                 'or verify_package on these versions and inspect passed and assertion coverage. '
                                 f'Use prepare_delivery if needed, then {submit} for this revision before running optional checks. '
                                 'When the requester asked for a visible draft, use share_with_operator when publishing '
                                 'or preview_version_ids when submitting. Choose only the files intended for the requester. '
                                 'Disclose any remaining acceptance gaps and yield to the reviewer.' + browser)}
    if purpose in ('task.approved', 'goal.close_ready') and payload.get('goal_close_ready'):
        return {'closure': ('Address any user answers before closing. If they require more work, update the '
                            'acceptance and arrange that work. Otherwise use get_goal.close_preview and, '
                            'if still ready, call close_goal with its confirmation. '
                            'Yield the turn while waiting on others.')}
    return None


def _add_assignment_guidance(payload, actor, collaboration):
    """Attach original operator guidance only to authorized task participants."""
    task = payload.get('task') or {}
    terms = task.get('terms') or {}
    purpose = payload.get('work_purpose', payload['delivery']['purpose'])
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
        """Retiring a stale lease may unblock another delivery in the same session."""
        while (claim := self._select_one()) is _RESELECT:
            pass
        return claim

    @staticmethod
    def _admitted(*, response, capacity, active_total, active_responses):
        if capacity <= 0 or active_total >= capacity:
            return False
        if capacity == 1:
            return True
        if response:
            return active_responses < capacity - 1
        return active_total - active_responses < capacity - 1

    def _active_workload(self):
        active_ids = tuple(turn.id for turn in self.runtime.active.values())
        if not active_ids:
            return 0, 0
        placeholders = ','.join('?' for _ in active_ids)
        rows = self.db.execute(f'''
            SELECT s.turn_id, d.purpose, m.sender_id, m.kind
            FROM scheduled_turns s
            JOIN message_deliveries d USING(event_id, session_id, purpose)
            JOIN team_messages m ON m.id = d.message_id
            WHERE s.turn_id IN ({placeholders})
        ''', active_ids).fetchall()
        responses = {
            row['turn_id'] for row in rows
            if _is_response_delivery(row['purpose'], row['sender_id'], row['kind'])
        }
        return len(active_ids), len(responses)

    def _can_claim(self, *, response):
        capacity = self.runtime.pressure.capacity(self.max_parallel)
        active_total, active_responses = self._active_workload()
        return self._admitted(
            response=response,
            capacity=capacity,
            active_total=active_total,
            active_responses=active_responses,
        )

    def _select_one(self):
        self.runtime.recovery.check_exhaustion()
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.runtime.recovery.pump()
            capacity = self.runtime.pressure.capacity(self.max_parallel)
            active_total, active_responses = self._active_workload()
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
                       m.team_id, m.sender_id, m.kind, s.turn_id
                FROM message_deliveries d
                JOIN team_messages m ON m.id = d.message_id
                LEFT JOIN scheduled_turns s ON s.event_id = d.event_id
                    AND s.session_id = d.session_id AND s.purpose = d.purpose
                LEFT JOIN turns t ON t.id = s.turn_id
                LEFT JOIN waiting w ON w.role = d.session_id
                LEFT JOIN work_recovery r ON r.turn_id=s.turn_id
                WHERE ((t.status IN ('recoverable', 'yielded') AND d.status = 'running')
                       OR (s.turn_id IS NULL AND d.status = 'pending'))
                  AND NOT EXISTS (SELECT 1 FROM goal_budget_pauses b
                                  WHERE b.source_id=r.source_id AND b.decision IS NULL)
                  AND NOT EXISTS (
                      SELECT 1 FROM turns live WHERE live.role = d.session_id
                      AND live.status IN ('running', 'recoverable')
                      AND (s.turn_id IS NULL OR live.id != s.turn_id)
                  )
                ORDER BY CASE WHEN t.status = 'recoverable' THEN 0
                              WHEN t.status='yielded' AND r.reason='checkpoint' THEN 5
                              WHEN d.purpose = 'task.replan' THEN 0
                              WHEN d.purpose IN ('clarification.resume','clarification.correction')
                                   AND s.turn_id IS NULL THEN 0
                              WHEN d.purpose = 'task.delivery_requested' AND (w.queued_through IS NULL
                                   OR d.event_id <= w.queued_through) THEN 1
                              WHEN w.yielded_kind = 'assignment' AND s.turn_id IS NULL AND d.event_id = w.target_event THEN 1
                              WHEN t.status = 'yielded' THEN 4
                              WHEN m.kind = 'assignment' THEN 1
                              WHEN s.turn_id IS NULL AND d.event_id > w.queued_through
                               AND m.kind <> 'supplement'
                               AND d.purpose NOT IN ('clarification.resume', 'clarification.correction') THEN 5
                              WHEN m.kind = 'supplement' OR d.purpose IN (
                                  'task.submitted', 'task.approved', 'delegation.proposal', 'message.correction',
                                  'clarification.resume', 'clarification.correction') THEN 2
                              WHEN d.purpose IN ('task.assigned', 'task.updated', 'task.ready', 'task.returned') THEN 3
                              ELSE 5 END,
                         -- A renewable checkpoint joins the back of the current queue.
                         -- Later chats wait until the next window, even under constant traffic.
                         CASE WHEN t.status='yielded' THEN julianday(COALESCE(r.updated_at,0),'unixepoch')
                              ELSE julianday(m.created_at) END, d.event_id
            ''').fetchall()
            paused_sources = {r[0] for r in self.db.execute(
                "SELECT source_id FROM goal_budget_pauses WHERE decision IS NULL")}
            for row in candidates:
                delivery = dict(row)
                session = delivery['session_id']
                if session in self.runtime.active:
                    continue
                response = _is_response_delivery(
                    delivery['purpose'], delivery['sender_id'], delivery['kind'],
                )
                if not self._admitted(
                    response=response,
                    capacity=capacity,
                    active_total=active_total,
                    active_responses=active_responses,
                ):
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
                        if self.runtime.recovery.retire_obsolete(delivery['turn_id']):
                            return _RESELECT
                        self.runtime.reopen_turn(delivery['turn_id'])
                        turn_id = delivery['turn_id']
                    else:
                        payload = self.collaboration.execution_input(delivery, principal)
                        if delivery['purpose'] == 'goal.terminal':
                            activation = self.collaboration.goal_lifecycle.next_eligible_queued_goal(delivery['team_id'])
                            if activation is None:
                                self.db.execute("""
                                    UPDATE message_deliveries SET status = 'completed'
                                    WHERE event_id = ? AND session_id = ? AND purpose = ? AND status = 'pending'
                                """, (delivery['event_id'], session, delivery['purpose']))
                                continue
                            payload['next_goal_activation'] = activation
                        key = self.runtime.recovery.prepare(delivery, payload, principal)
                        if key and paused_sources and self.runtime.recovery._source(delivery, payload) in paused_sources:
                            continue
                        if key is False:
                            self.db.execute("""INSERT OR IGNORE INTO consumed_notices VALUES (?,?,?)""",
                                            (delivery['event_id'], session, delivery['purpose']))
                            # Preserve the visible message but consume FYI and stale updates
                            # without launching a model turn.
                            self.db.execute("""UPDATE message_deliveries SET status = 'completed'
                                WHERE event_id = ? AND session_id = ? AND purpose = ? AND status = 'pending'""",
                                (delivery['event_id'], session, delivery['purpose']))
                            continue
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
                        self.runtime.recovery.claim(key, turn_id, payload)
                        if (delivery["purpose"] == "goal.plan" and self.collaboration.delegation.plan.exhausted(
                                payload["plan_action"]["goal_id"], delivery["event_id"])):
                            self.runtime._write_finish(turn_id, "failed", error=PLAN_LIMIT_ERROR)
                            continue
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
            if not self._can_claim(response=False):
                return None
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
        async with asyncio.TaskGroup() as services:
            monitor = services.create_task(self.runtime.environment.run())
            try:
                await self._dispatch_loop()
            finally:
                monitor.cancel()

    async def _dispatch_loop(self):
        while not self.runtime.closing:
            try:
                if self.collaboration.goal_lifecycle is not None:
                    self.collaboration.goal_lifecycle.expire_due_goals()
                self.runtime.recovery.check_exhaustion()
                with self.db:
                    self.runtime.recovery.maintain()
                while (not self.runtime.closing
                       and len(self.runtime.active) < self.runtime.pressure.capacity(self.max_parallel)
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
