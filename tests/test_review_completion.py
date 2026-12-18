import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from test_collaboration import OPERATOR, Sandbox, auth, bootstrap, snapshot
from test_delegation import context, ok, terms
from test_delivery_priority import scheduler
from test_scheduler import current_delivery, tool
from test_task_results import decision, publish, register, review, submission, submit


async def drain(queue):
    for _ in range(100):
        job = queue._claim_one()
        if job is None:
            return
        queue.runtime.launch(*job)
        await queue.runtime.active[job[0]].task
    raise AssertionError('queue did not drain')


@pytest.mark.parametrize('mode', ['text', 'invalid', 'valid', 'stale'])
def test_review_completion_and_retry(tmp_path, mode):
    class Model:
        attempts = 0
        recovered = False

        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            request = payload.get('review_request')
            if not request:
                return {'role': 'assistant', 'content': 'Noted'}
            self.attempts += 1
            sub = request['submission']
            if self.recovered and messages[-1]['role'] == 'tool':
                return {'role': 'assistant', 'content': 'Review complete'}
            if (self.attempts == 1 and mode in ('invalid', 'valid')) or self.recovered:
                body = {**decision(), 'task_id': sub['task_id'], 'submission_id': sub['id']}
                if mode == 'invalid' and not self.recovered:
                    body['findings'][0]['criterion'] = 2
                return tool('review_result', f'review-{self.attempts}', body)
            return {'role': 'assistant', 'content': 'Review complete'}

    model = Model()
    app = create_app(model=model, sandbox=Sandbox(), search=object(), bootstrap=bootstrap,
                     operator_token=OPERATOR, state_dir=tmp_path, schedule=False)
    with TestClient(app) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        task_id = register(client, base, lead['member_id'], tokens, goal,
                           terms(owner['member_id'], reviewer['member_id']))
        task = f'{base}/tasks/{task_id}'
        version = publish(client, base, owner, [lead, reviewer], b'evidence')
        submitted = ok(submit(client, task, tokens[owner['member_id']], submission(version)))
        queue = scheduler(client)
        client.portal.call(drain, queue)

        def status():
            return dict(queue.db.execute('''SELECT s.turn_id, t.status, d.status AS delivery_status
                FROM scheduled_turns s JOIN turns t ON t.id=s.turn_id
                JOIN message_deliveries d USING(event_id,session_id,purpose)
                WHERE s.purpose='task.submitted' AND s.session_id=?''', (reviewer['session_id'],)).fetchone())

        row = client.portal.call(status)
        events = client.portal.call(lambda: [r[0] for r in queue.db.execute(
            'SELECT type FROM events WHERE turn_id=?', (row['turn_id'],))])
        endpoint = f"/v1/sessions/{reviewer['session_id']}/turns/{row['turn_id']}/retry"
        if mode == 'valid':
            assert row['status'] == 'completed'
            assert 'review.reminded' not in events
            assert ok(client.get(task, headers=auth(tokens[reviewer['member_id']])))['status'] == 'accepted'
            return
        assert row['status'] == row['delivery_status'] == 'failed'
        assert events.count('review.reminded') == 1
        assert events.count('review.incomplete') == 1
        assert not any(endpoint in m['text'] for m in snapshot(client, base, OPERATOR)['messages'])
        state = ok(client.get(f"{base}/activity", headers=auth(OPERATOR)))['workflow']
        assert any(item['status'] == 'retrying' for item in state.values())
        assert ok(client.get(task, headers=auth(tokens[reviewer['member_id']])))['status'] == 'pending_review'
        if mode == 'stale':
            ok(review(client, task, tokens[reviewer['member_id']], submitted['submission_id'], decision()))
            assert client.post(endpoint, headers=auth(OPERATOR)).status_code == 409
            return
        model.recovered = True
        assert client.post(endpoint, headers=auth(OPERATOR)).status_code == 202
        client.portal.call(drain, queue)
        assert client.portal.call(status)['status'] == 'completed'
        assert ok(client.get(task, headers=auth(tokens[reviewer['member_id']])))['status'] == 'accepted'
        assert client.portal.call(lambda: queue.db.execute(
            "SELECT count(*) FROM events WHERE turn_id=? AND type='review.reminded'", (row['turn_id'],)).fetchone()[0]) == 1


def test_reviewer_clarifies_against_authorized_assignment_then_decides(tmp_path):
    from test_collaboration import send

    class Model:
        saw_rejection = False
        resumed = False

        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            if not payload.get('review_request'):
                return {'role': 'assistant', 'content': 'Noted'}
            if payload['delivery']['purpose'] == 'clarification.resume':
                assert payload['answers'][0]['text'] == 'Use the documented criterion.'
                self.resumed = True
                sub = payload['review_request']['submission']
                if messages[-1]['role'] != 'tool':
                    return tool('review_result', 'resumed-review', {**decision(),
                                'task_id': sub['task_id'], 'submission_id': sub['id']})
                return {'role': 'assistant', 'content': 'Reviewed'}
            if messages[-1]['role'] == 'tool':
                result = json.loads(messages[-1]['content'])
                assert not result['ok']
                self.saw_rejection = True
                source = payload['task']['source_message_id']
            else:
                source = payload['message']['id']
            return tool('ask_human', 'question-valid' if self.saw_rejection else 'question-private',
                        {'request_id': 'q-valid' if self.saw_rejection else 'q-private',
                         'source_message_id': source, 'text': 'Which criterion should be used?'})

    model = Model()
    app = create_app(model=model, sandbox=Sandbox(), search=object(), bootstrap=bootstrap,
                     operator_token=OPERATOR, state_dir=tmp_path, schedule=False)
    with TestClient(app) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        task_id = register(client, base, lead['member_id'], tokens, goal,
                           terms(owner['member_id'], reviewer['member_id']))
        task = f'{base}/tasks/{task_id}'
        version = publish(client, base, owner, [lead, reviewer], b'evidence')
        submitted = ok(submit(client, task, tokens[owner['member_id']], submission(version)))
        queue = scheduler(client)
        client.portal.call(drain, queue)
        questions = snapshot(client, base, OPERATOR)['questions']
        assert model.saw_rejection and len(questions) == 1
        question = questions[0]
        assert not any(m['id'] == question['question_id']
                       for m in snapshot(client, base, tokens[owner['member_id']])['messages'])
        row = client.portal.call(lambda: dict(queue.db.execute('''SELECT t.status FROM scheduled_turns s
            JOIN turns t ON t.id=s.turn_id WHERE s.purpose='task.submitted' AND s.session_id=?''',
            (reviewer['session_id'],)).fetchone()))
        assert row['status'] == 'waiting_human'
        send(client, base, OPERATOR, request_id='review-answer', text='Use the documented criterion.',
             reply_to=question['question_id'])
        assert not any(m['text'] == 'Use the documented criterion.'
                       for m in snapshot(client, base, tokens[owner['member_id']])['messages'])
        client.portal.call(drain, queue)
        assert model.resumed
        view = ok(client.get(task, headers=auth(tokens[reviewer['member_id']])))
        assert view['status'] == 'accepted'
        assert view['result']['submissions'][-1]['id'] == submitted['submission_id']


def test_review_cannot_bridge_to_unrelated_assignment(tmp_path):
    from test_collaboration import send

    app = create_app(model=object(), sandbox=Sandbox(), search=object(), bootstrap=bootstrap,
                     operator_token=OPERATOR, state_dir=tmp_path, schedule=False)
    with TestClient(app) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        other = send(client, base, OPERATOR, request_id='other-assignment', text='Other work', kind='assignment')
        task_id = register(client, base, lead['member_id'], tokens, goal,
                           terms(owner['member_id'], reviewer['member_id']))
        version = publish(client, base, owner, [lead, reviewer], b'evidence')
        ok(submit(client, f'{base}/tasks/{task_id}', tokens[owner['member_id']], submission(version)))
        service = app.state.collaboration
        work = client.portal.call(lambda: service.db.execute("""SELECT message_id FROM message_deliveries
            WHERE purpose='task.submitted' AND session_id=? ORDER BY event_id DESC LIMIT 1""",
            (reviewer['session_id'],)).fetchone()[0])
        arguments = json.dumps({'request_id': 'wrong-source', 'source_message_id': other['message_id'],
                                'text': 'Question'})
        result = client.portal.call(lambda: service.execute_tool(reviewer['session_id'], 'ask_human', arguments,
                                                                 work_message_id=work))
        assert not result['ok']
        assert snapshot(client, base, OPERATOR)['questions'] == []


@pytest.mark.parametrize('mode', ['valid', 'invalid', 'stale'])
def test_last_budget_step_review_receipt_controls_completion(tmp_path, mode):
    class Model:
        count = 0

        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            request = payload.get('review_request')
            if not request:
                return {'role': 'assistant', 'content': 'Noted'}
            self.count += 1
            if self.count == 2:
                sub = request['submission']
                body = {**decision(), 'task_id': sub['task_id'], 'submission_id': sub['id']}
                if mode == 'invalid':
                    body['findings'][0]['criterion'] = 2
                if mode == 'stale':
                    from collaboration_runtime.task_results import ReviewResultInput
                    service = app.state.collaboration
                    actor = service.auth.member(reviewer['session_id'])
                    service.delegation.results.command(actor.team_id, actor, sub['task_id'],
                        ReviewResultInput.model_validate(decision()), submission_id=sub['id'])
                    body['request_id'] = 'stale-review-attempt'
                action = tool('review_result', 'last-review', body)['tool_calls'][0]
                companion = tool('list_participants', 'last-companion', {})['tool_calls'][0]
                return {'role': 'assistant', 'content': None, 'tool_calls': [action, companion]}
            return {'role': 'assistant', 'content': 'Done'}

    model = Model()
    app = create_app(model=model, sandbox=Sandbox(), search=object(), bootstrap=bootstrap,
                     operator_token=OPERATOR, state_dir=tmp_path, schedule=False)
    with TestClient(app) as client:
        app.state.runtime.max_steps = 1
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        task_id = register(client, base, lead['member_id'], tokens, goal,
                           terms(owner['member_id'], reviewer['member_id']))
        task = f'{base}/tasks/{task_id}'
        version = publish(client, base, owner, [lead, reviewer], b'evidence')
        ok(submit(client, task, tokens[owner['member_id']], submission(version)))
        queue = scheduler(client)
        client.portal.call(drain, queue)

        def facts():
            row = queue.db.execute('''SELECT t.id,t.status,t.history FROM turns t JOIN scheduled_turns s
                ON s.turn_id=t.id WHERE s.purpose='task.submitted' AND s.session_id=?''',
                (reviewer['session_id'],)).fetchone()
            events = [r[0] for r in queue.db.execute('SELECT type FROM events WHERE turn_id=?', (row['id'],))]
            return dict(row), events

        row, events = client.portal.call(facts)
        if mode == 'valid':
            assert row['status'] == 'completed'
            assert model.count == 2
            assert 'model.step_limit' not in events
            assert 'model.retry_requested' not in events
            history = json.loads(row['history'])
            assert [item['tool_call_id'] for item in history if item['role'] == 'tool'][-2:] == [
                'last-review', 'last-companion']
            assert ok(client.get(task, headers=auth(tokens[reviewer['member_id']])))['status'] == 'accepted'
        elif mode == 'invalid':
            assert row['status'] == 'failed'
            assert ok(client.get(task, headers=auth(tokens[reviewer['member_id']])))['status'] == 'pending_review'
        else:
            assert row['status'] == 'completed' and 'model.step_limit' not in events
            assert ok(client.get(task, headers=auth(tokens[reviewer['member_id']])))['status'] == 'accepted'
