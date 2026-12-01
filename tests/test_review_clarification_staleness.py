import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from test_collaboration import OPERATOR, Sandbox, bootstrap, send, snapshot
from test_delegation import context, ok, terms
from test_delivery_priority import scheduler
from test_review_completion import drain
from test_scheduler import current_delivery, tool
from test_task_results import decision, publish, register, review, submission, submit


@pytest.mark.parametrize('stale', [False, True])
def test_review_clarification_resumes_only_if_submission_still_pending(tmp_path, stale):
    class Model:
        work_id = None
        source_id = None
        resumes = []

        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            if payload['delivery']['purpose'] == 'clarification.resume':
                if not self.resumes:
                    self.resumes.append(payload)
                request = payload.get('review_request')
                if request and messages[-1]['role'] != 'tool':
                    sub = request['submission']
                    return tool('review_result', 'decision', {**decision(), 'task_id': sub['task_id'],
                                                            'submission_id': sub['id']})
                return {'role': 'assistant', 'content': 'Done'}
            if payload.get('review_request'):
                self.work_id = payload['message']['id']
                self.source_id = payload['task']['source_message_id']
                return tool('ask_human', 'question', {'request_id': 'q1', 'source_message_id': self.source_id,
                                                       'text': 'First question?'})
            return {'role': 'assistant', 'content': 'Noted'}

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
        first = snapshot(client, base, OPERATOR)['questions'][0]['question_id']
        second = client.portal.call(lambda: app.state.collaboration.execute_tool(
            reviewer['session_id'], 'ask_human', json.dumps({'request_id': 'q2',
            'source_message_id': model.source_id, 'text': 'Second question?'}), work_message_id=model.work_id))
        assert second['ok']
        send(client, base, OPERATOR, request_id='a1', text='First answer', reply_to=first)
        if stale:
            ok(review(client, task, tokens[reviewer['member_id']], submitted['submission_id'], decision()))
        send(client, base, OPERATOR, request_id='a2', text='Second answer',
             reply_to=second['result']['question']['question_id'])
        client.portal.call(drain, queue)
        if stale:
            assert not model.resumes
            row = client.portal.call(lambda: queue.db.execute('''SELECT status FROM message_deliveries
                WHERE session_id=? AND purpose='clarification.resume' ''', (reviewer['session_id'],)).fetchone())
            assert row['status'] == 'completed'
        else:
            assert len(model.resumes) == 1
            assert [answer['text'] for answer in model.resumes[0]['answers']] == ['First answer', 'Second answer']
            assert model.resumes[0]['review_request']['submission']['id'] == submitted['submission_id']
