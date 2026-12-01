import threading

from fastapi.testclient import TestClient

from test_collaboration import auth, events, snapshot
from test_delegation import action, app, confirm_all, context, create, key, ok, terms
from test_scheduler import Sandbox, application, current_delivery, wait_until


def register(client, base, lead, owner, reviewer, tokens, goal, **extra):
    draft = create(client, base, tokens[lead['member_id']], goal,
                   terms(owner['member_id'], reviewer['member_id']), **extra)
    confirm_all(client, draft['proposal_id'], tokens)
    return ok(action(client, draft['proposal_id'], tokens[lead['member_id']],
                     'update' if 'task_id' in extra else 'assign'))


def test_notice_is_visible_and_only_owner_has_pending_work(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        cursor = snapshot(client, base, tokens[lead['member_id']])['cursor']
        first = register(client, base, lead, owner, reviewer, tokens, goal)
        second = register(client, base, lead, owner, reviewer, tokens, goal,
                          task_id=first['task_id'], base_revision=1)
        db = client.app.state.runtime.db
        for receipt, purpose in ((first, 'task.assigned'), (second, 'task.updated')):
            seen = events(client, base, tokens[lead['member_id']], after=cursor)
            assert any(kind == purpose and data['task']['id'] == receipt['task_id'] for kind, data, _ in seen)
            assert any(kind == 'message.created' and data['message']['id'] == receipt['notification_message_id'] for kind, data, _ in seen)
            rows = client.portal.call(lambda: [dict(row) for row in db.execute(
                'SELECT session_id,status FROM message_deliveries WHERE message_id=? AND purpose=?',
                (receipt['notification_message_id'], purpose))])
            assert {row['session_id']: row['status'] for row in rows} == {
                lead['session_id']: 'completed', owner['session_id']: 'pending'}
        own = register(client, base, lead, lead, reviewer, tokens, goal)
        pending = ok(client.get(f"{base}/deliveries", headers=auth(tokens[lead['member_id']])))
        assert any(d['message_id'] == own['notification_message_id'] and d['purpose'] == 'task.assigned' for d in pending)


def test_scheduler_runs_two_owners_concurrently_without_lead_fyi_call(tmp_path):
    class Model:
        def __init__(self):
            self.calls = []
            self.lock = threading.Lock()
            self.both = threading.Event()

        async def complete(self, messages, tools):
            import asyncio
            payload = current_delivery(messages)
            if payload['delivery']['purpose'] == 'task.assigned':
                with self.lock:
                    self.calls.append(payload['task']['terms']['owner_id'])
                    if len(self.calls) == 2:
                        self.both.set()
                assert await asyncio.to_thread(self.both.wait, 8)
            return {'role': 'assistant', 'content': 'Done'}

    model = Model()
    with TestClient(application(tmp_path, model, Sandbox())) as client:
        base, lead, others, tokens, goal = context(client)
        owner1, owner2, reviewer = others[:3]
        register(client, base, lead, owner1, reviewer, tokens, goal)
        register(client, base, lead, owner2, reviewer, tokens, goal)
        wait_until(lambda: model.both.is_set())
        assert sorted(model.calls) == sorted([owner1['member_id'], owner2['member_id']])


def test_input_versions_keep_separate_readable_notices(tmp_path):
    from functools import partial
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        version = client.portal.call(partial(
            client.app.state.workspace.artifacts.publish, team_id=base.rsplit('/', 1)[-1],
            author_session_id=lead['session_id'], source_path='input.txt', content=b'input',
            reader_session_ids=[owner['session_id'], reviewer['session_id']],
        ))
        draft = create(client, base, tokens[lead['member_id']], goal,
                       terms(owner['member_id'], reviewer['member_id'], input_version_ids=[version['version_id']]))
        confirm_all(client, draft['proposal_id'], tokens)
        receipt = ok(action(client, draft['proposal_id'], tokens[lead['member_id']], 'assign'))
        db = client.app.state.runtime.db
        rows = client.portal.call(lambda: [dict(row) for row in db.execute('''
            SELECT d.session_id,d.status,d.message_id FROM message_deliveries d
            JOIN delegation_notifications n ON n.message_id=d.message_id
            WHERE n.event_id=? AND d.purpose='task.assigned'
        ''', (receipt['event_id'],))])
        assert {row['session_id']: row['status'] for row in rows} == {
            lead['session_id']: 'completed', owner['session_id']: 'pending'}
        assert len({row['message_id'] for row in rows}) == 2


def test_stale_unclaimed_assignment_update_and_ready_are_consumed(tmp_path):
    from collaboration_runtime.scheduler import DeliveryScheduler
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        old_owner, new_owner, reviewer = others[:3]
        first = register(client, base, lead, old_owner, reviewer, tokens, goal)
        second = register(client, base, lead, old_owner, reviewer, tokens, goal,
                          task_id=first['task_id'], base_revision=1)
        state = client.app.state

        def add_old_ready():
            service = state.delegation
            task = service._task(base.rsplit('/', 1)[-1], first['task_id'])
            actor = state.collaboration.auth.member(lead['session_id'])
            event = service.results._event(task, 'ready', 'task.ready')
            message = service._notify(task['team_id'], actor, event, recipient=old_owner['member_id'],
                                      targets=[old_owner['session_id']], text='ready', mentions=[], purpose='task.ready')
            service.db.commit()
            return message

        ready_message = client.portal.call(add_old_ready)
        third = register(client, base, lead, new_owner, reviewer, tokens, goal,
                         task_id=first['task_id'], base_revision=2)

        def claim():
            db = state.runtime.db
            keep = (first['notification_message_id'], second['notification_message_id'], ready_message,
                    third['notification_message_id'])
            db.execute("UPDATE message_deliveries SET status='completed' WHERE purpose NOT IN ('task.assigned','task.updated','task.ready')")
            # Simulate a historical non-owner FYI that was pending under the old policy.
            db.execute("UPDATE message_deliveries SET status='pending' WHERE message_id=? AND session_id=?",
                       (third['notification_message_id'], lead['session_id']))
            db.commit()
            scheduler = DeliveryScheduler(state.runtime, state.collaboration, state.workspace)
            claimed = scheduler._claim_one()
            assert scheduler._claim_one() is None
            rows = [dict(row) for row in db.execute(
                "SELECT message_id,session_id,status FROM message_deliveries WHERE message_id IN (?,?,?,?)", keep)]
            return claimed, rows

        claimed, rows = client.portal.call(claim)
        assert claimed is not None and claimed[0] == new_owner['session_id']
        by_delivery = {(row['message_id'], row['session_id']): row['status'] for row in rows}
        for msg in (first['notification_message_id'], second['notification_message_id'], ready_message):
            assert by_delivery[msg, old_owner['session_id']] == 'completed'
        assert by_delivery[third['notification_message_id'], lead['session_id']] == 'completed'
        assert by_delivery[third['notification_message_id'], new_owner['session_id']] == 'running'
