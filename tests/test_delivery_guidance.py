import json
import queue
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from collaboration_runtime.scheduler import _delivery_guidance, _add_assignment_guidance
from collaboration_runtime.sandbox import DockerSandbox
from collaboration_runtime.teams import TeamNotFound
from collaboration_runtime.runtime import DELIVERY_PROMPT
from collaboration_runtime.context_window import _compact_delivery
from collaboration_runtime.delegation import DelegationService
from collaboration_runtime.teams import LeadDecision
from test_collaboration import OPERATOR, ROOT, Sandbox, auth, send


def test_stage_guidance_is_scoped():
    def payload(purpose, **extra):
        return {"delivery": {"purpose": purpose}, **extra}
    assignment = payload('message', message={'kind': 'assignment'})
    assignment_guidance = _delivery_guidance(assignment, 'lead')['assignment']
    assert all(term in assignment_guidance for term in ('original request', 'source restrictions',
        'assignment_guidance', 'soft target', 'host-enforced deadline', 'formal first review',
        'companion outputs', 'output_grants', 'evidence_versions', 'check_task_handoff'))
    assert '20 minutes' not in assignment_guidance
    assert _delivery_guidance(payload('message', message={'kind': 'chat'}), 'lead') is None
    task = {'id': 't', 'revision': 1, 'terms': {'owner_id': 'owner'}}
    for purpose in ('task.assigned', 'task.ready', 'task.updated', 'task.returned'):
        owner_guidance = _delivery_guidance(payload(purpose, task=task), 'owner')['delivery']
        assert 'submit_result' in owner_guidance
        assert 'time budget or stage target in the task terms as soft guidance' in owner_guidance
        assert 'evidence note' in owner_guidance
        assert 'outside data is forbidden' in owner_guidance and 'do not retrieve sources' in owner_guidance
        assert _delivery_guidance(payload(purpose, task=task), 'reviewer') is None
    assert 'notice' in _delivery_guidance(payload('task.submitted'), 'observer')
    submitted = payload('task.submitted', review_request={
        'submission': {'id': 's', 'task_id': 't', 'task_revision': 1},
    })
    review = _delivery_guidance(submitted, 'reviewer')['review']
    assert 'evidence' in review['guidance']
    assert 'Independently reconcile computed claims with their source figures' in review['guidance']
    assert 'after a targeted check' in review['guidance']
    assert 'review_request.packet' in review['guidance']
    assert 'Verify submitter claims' in review['guidance']
    assert review['arguments'] == {'task_id': 't', 'expected_revision': 1, 'submission_id': 's'}
    assert _delivery_guidance(payload('task.approved'), 'lead') is None
    assert 'close_goal' in _delivery_guidance(payload('task.approved', goal_close_ready=True), 'lead')['closure']
    assert 'assign_task' in _delivery_guidance(payload('delegation.proposal', proposal_action='assign_task'))['proposal']
    assert 'formal task delivery' in _delivery_guidance(payload('delegation.proposal'))['proposal']


def test_environment_guidance_reflects_configured_sandbox(tmp_path):
    payload = {'delivery': {'purpose': 'message'}, 'message': {'kind': 'assignment'}}
    default = _delivery_guidance(payload, sandbox=DockerSandbox(tmp_path))['assignment']
    custom = _delivery_guidance(payload, sandbox=DockerSandbox(tmp_path, image='custom:local'))['assignment']
    assert 'Python 3.12 slim' in default
    assert 'Python 3.12 slim' not in custom
    assert 'configured Docker image' in custom and 'network disabled' in custom
    assert 'Docker image' not in _delivery_guidance(payload)['assignment']


def test_task_guidance_is_scoped_to_authorized_owner_and_reviewer():
    class DB:
        guidance = {'guidance': 'First review in 20 minutes'}
        def execute(self, *_):
            return self
        def fetchone(self):
            return self.guidance
    class Collaboration:
        db = DB()
        visible = True
        def get_message(self, team_id, actor, source):
            if not self.visible:
                raise TeamNotFound('private')
            return {'kind': 'assignment', 'sender_id': 'local-operator'}
    collab = Collaboration()
    task = {'source_message_id': 'source', 'terms': {'owner_id': 'owner', 'reviewer_id': 'reviewer'}}
    for purpose, member, extra in [('task.ready', 'owner', {}),
                                    ('task.submitted', 'reviewer', {'review_request': { 'submission': {} }})]:
        payload = {'delivery': {'purpose': purpose}, 'task': task, **extra}
        actor = SimpleNamespace(id=member, team_id='team')
        _add_assignment_guidance(payload, actor, collab)
        assert payload['assignment_guidance'] == 'First review in 20 minutes'
        collab.visible = False
        payload.pop('assignment_guidance')
        _add_assignment_guidance(payload, actor, collab)
        assert 'assignment_guidance' not in payload
        collab.visible = True
        collab.db.guidance = None
        _add_assignment_guidance(payload, actor, collab)
        assert 'assignment_guidance' not in payload
        collab.db.guidance = {'guidance': 'First review in 20 minutes'}


def test_compaction_retains_stage_guidance():
    payload = {'delivery': {'purpose': 'message'}, 'message': {'kind': 'assignment'},
               'assignment_guidance': 'operator intent', 'platform_guidance': {'assignment': 'act'},
               'proposal_action': 'assign_task', 'goal_close_ready': True}
    result = json.loads(_compact_delivery({'role': 'user', 'content': json.dumps(payload)})['content'])
    for key in ('assignment_guidance', 'platform_guidance', 'proposal_action', 'goal_close_ready'):
        assert result[key] == payload[key]


def test_proposal_action_uses_current_version_and_authorization():
    service = object.__new__(DelegationService)
    class DB:
        def execute(self, *_):
            return self
        def fetchone(self):
            return {'event_id': 1}
    service.db = DB()
    record = {'id': 'p', 'version': 1}
    current = {'id': 'p', 'version': 1, 'status': 'open', 'proposer_id': 'p1',
               'required_member_ids': ['p1', 'p2'], 'confirmation_ids': ['p1', 'p2'], 'task_id': None}
    service._event_record = lambda *_: ('proposal.confirmed', record)
    service._can_read = lambda *_: True
    service._visible_proposal = lambda *_: current
    latest = {'version': 1}
    service._proposal = lambda *_: latest
    actor = SimpleNamespace(team_id='team', id='p1')
    assert service.execution_context('m', actor)['proposal_action'] == 'assign_task'
    assert service._proposal_receipt(current, 1, actor_id='p1')['proposal_action'] == 'assign_task'
    assert 'proposal_action' not in service._proposal_receipt(current, 1, actor_id='p2')
    current['task_id'] = 't'
    assert service.execution_context('m', actor)['proposal_action'] == 'update_task'
    latest['version'] = 2
    assert 'proposal_action' not in service.execution_context('m', actor)
    assert service.execution_context('m', actor)['proposal']['version'] == 1
    latest['version'] = 1
    current['confirmation_ids'] = ['p1']
    assert 'proposal_action' not in service.execution_context('m', actor)
    current['confirmation_ids'].append('p2')
    actor.id = 'p2'
    assert 'proposal_action' not in service.execution_context('m', actor)
    service._can_read = lambda *_: False
    assert service.execution_context('m', actor) is None


def test_close_guidance_only_when_lead_preview_ready():
    service = object.__new__(DelegationService)
    class DB:
        def execute(self, *_):
            return self
        def fetchone(self):
            return {'event_id': 1}
    service.db = DB()
    task = {'id': 'task', 'goal_id': 'goal', 'terms': {'reviewer_id': 'reviewer'}}
    service._event_record = lambda *_: ('task.approved', task)
    service._can_read = lambda *_: True
    service.results = SimpleNamespace(event_reference=lambda *_: {})
    preview = {'confirmation': None}
    lifecycle = SimpleNamespace(get_goal=lambda *_: {'close_preview': preview})
    service.collaboration = SimpleNamespace(goal_lifecycle=lifecycle,
                                            teams=SimpleNamespace(get=lambda *_: {'lead_member_id': 'lead'}))
    actor = SimpleNamespace(team_id='team', id='lead')
    assert 'goal_close_ready' not in service.execution_context('m', actor)
    preview['confirmation'] = 'confirmed'
    assert service.execution_context('m', actor)['goal_close_ready'] is True
    actor.id = 'owner'
    assert 'goal_close_ready' not in service.execution_context('m', actor)


@pytest.mark.parametrize(("sample_prefix", "lead_role", "owner_role", "brief"), [
    ("scenario_2", "chief_editor", "reporter", "Aim for a first review in 20 minutes; start with verifiable sources."),
    ("scenario_3", "fund_manager", "research", "Start with a draft allocation and documented assumptions."),
])
def test_first_delivery_guides_other_course_teams(tmp_path, sample_prefix, lead_role, owner_role, brief):
    sample = next((ROOT / "test samples").glob(f"{sample_prefix}*"))
    roster = (sample / "01_role_initialization.md").read_text(encoding="utf-8")
    raw_task = (sample / "02_task_1.md").read_text(encoding="utf-8")
    official = re.search(r"```text\s*\n(.*?)\n```", raw_task, re.S).group(1)
    deliveries = queue.SimpleQueue()

    class Capture:
        async def complete(self, messages, tools):
            deliveries.put(json.loads(messages[-1]["content"]))
            return {"role": "assistant", "content": "Ready"}

    async def bootstrap(roles):
        return LeadDecision(role_id=lead_role, reason="Coordinates")

    with TestClient(create_app(model=Capture(), sandbox=Sandbox(), state_dir=tmp_path,
                               bootstrap=bootstrap, operator_token=OPERATOR, schedule=True)) as client:
        created = client.post("/v1/teams", headers=auth(OPERATOR), json={"request_id": "team", "roster": roster})
        assert created.status_code == 201, created.text
        team = created.json()
        owner = next(member for member in team["members"] if member["role_id"] == owner_role)
        send(client, f"/v1/teams/{team['team_id']}", OPERATOR, request_id="assignment", kind="assignment",
             text=official, assignment_guidance=brief)
        payload = deliveries.get(timeout=5)
        assert payload["message"]["text"] == official
        assert payload["assignment_guidance"] == brief
        assert "original request" in payload["platform_guidance"]["assignment"]
        assert "relevant task terms as a soft target" in payload["platform_guidance"]["assignment"]

        delivery = {"delivery": {"purpose": "task.ready"}, "task": {"terms": {"owner_id": owner["member_id"]}}}
        guidance = _delivery_guidance(delivery, owner["member_id"])["delivery"]
        assert "publish the exact result and evidence" in guidance and "submit_result" in guidance
        assert "before running optional checks" in guidance

@pytest.mark.parametrize('private', [False, True])
def test_scheduler_delivers_original_guidance_to_formal_participants(tmp_path, private):
    from test_collaboration import setup_team
    from test_delegation import action, confirm_all, create, key, ok, terms
    from test_scheduler import application, wait_until
    from test_task_results import publish, submission

    received = queue.SimpleQueue()
    class Capture:
        async def complete(self, messages, tools):
            if messages[-1]['role'] == 'user':
                payload = json.loads(messages[-1]['content'])
                if 'delivery' in payload:  # Exclude a review reminder that can arrive before the test reads the queue.
                    received.put(payload)
            return {'role': 'assistant', 'content': 'Done'}

    with TestClient(application(tmp_path, Capture(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        owner, reviewer = (lead, lead) if private else others[:2]
        lead_id, owner_id, reviewer_id = (m['member_id'] for m in (lead, owner, reviewer))
        brief = 'First review within 20 minutes'
        source = send(client, base, OPERATOR, request_id=key(), kind='assignment', text='Preview',
                      assignment_guidance=brief, **({'recipient_id': lead_id} if private else {}))
        goal = ok(client.post(f'{base}/goals', headers=auth(tokens[lead_id]), json={
            'request_id': key(), 'source_message_id': source['message_id']}))['goal_id']
        proposal = create(client, base, tokens[lead_id], goal, terms(owner_id, reviewer_id))['proposal_id']
        confirm_all(client, proposal, tokens)
        task = ok(action(client, proposal, tokens[lead_id], 'assign'))['task_id']
        seen = []
        def capture(purpose):
            while not received.empty():
                seen.append(received.get())
            return next((p for p in seen if p['delivery']['purpose'] == purpose
                         and p.get('task', {}).get('id') == task), None)
        owner_input = wait_until(lambda: capture('task.assigned'))
        assert owner_input['assignment_guidance'] == brief
        version = publish(client, base, owner, [reviewer], b'preview')
        ok(client.post(f'{base}/tasks/{task}/submissions', headers=auth(tokens[owner_id]),
                       json=submission(version)))
        review_input = wait_until(lambda: capture('task.submitted'))
        assert review_input['assignment_guidance'] == brief and review_input.get('review_request')
        if private:
            outsider = others[0]
            assert client.get(f"{base}/messages/{source['message_id']}", headers=auth(tokens[outsider['member_id']])).status_code == 404
            assert all(p['delivery']['session_id'] != outsider['session_id'] or
                       p.get('assignment_guidance') != brief for p in seen)


def test_harness_paths_reflect_the_real_delivery_and_browser_availability(tmp_path):
    task = {"id": "t", "revision": 1, "terms": {"owner_id": "owner"}}
    resumed = {"delivery": {"purpose": "clarification.resume"}, "work_purpose": "task.assigned", "task": task}
    plain = _delivery_guidance(resumed, "owner", DockerSandbox(tmp_path)) or {}
    for name in ("get_current_work", "prepare_delivery", "submit_with_evidence", "apply_patch",
                 "run_validation", "verify_package"):
        assert name in plain.get("delivery", "")
    assert "browser=true" not in plain["delivery"]
    browser = DockerSandbox(tmp_path, browser_image="example:local")
    assert "browser=true" in _delivery_guidance(resumed, "owner", browser)["delivery"]
    review = {"delivery": {"purpose": "task.submitted"}, "review_request": {
        "submission": {"id": "s", "task_id": "t", "task_revision": 1}}}
    advice = _delivery_guidance(review, "reviewer", browser)["review"]["guidance"]
    assert "browser=true" in advice and "run_validation" in advice and "review_result" in advice


def test_owner_gets_scoped_environment_and_first_change_guidance(tmp_path):
    payload = {"delivery": {"purpose": "task.assigned"}, "task": {"terms": {"owner_id": "builder"}}}
    default = _delivery_guidance(payload, "builder", DockerSandbox(tmp_path))["delivery"]
    assert "Python 3.12 slim" in default and "/workspace" in default
    assert "network disabled" in default and "one verifiable change" in default
    assert "do not repeat" in default and "test" in default
    custom = _delivery_guidance(payload, "builder", DockerSandbox(tmp_path, image="different"))["delivery"]
    assert "Python 3.12 slim" not in custom and "configured Docker image" in custom
    assert "Docker image" not in _delivery_guidance(payload, "builder")["delivery"]
    assert _delivery_guidance(payload, "observer", DockerSandbox(tmp_path)) is None


def test_lead_receives_replanning_constraints():
    payload = {"delivery": {"purpose": "task.replan"}, "blocker": {"requires_narrower_step": True}}
    guidance = _delivery_guidance(payload)["replan"]
    for field in ("completed", "next_step", "expected_result", "verification", "deferred"):
        assert field in guidance
    assert "one file" in guidance and "revision" in guidance
