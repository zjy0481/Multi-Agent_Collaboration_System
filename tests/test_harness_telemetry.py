"""Evaluation statistics respect the operator's visible delivery scope."""
import json

from fastapi.testclient import TestClient

from collaboration_runtime.model import model_request_context
from test_collaboration import OPERATOR, auth
from test_delegation import ok, terms
from test_delivery_priority import scheduler
from test_evaluation_reports import report
from test_goal_lifecycle import terminate
from test_harness_recovery import build, service, run_until_idle
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import decision, publish, register, submission


def test_operator_accepted_usage_only_includes_readable_formal_deliveries(tmp_path):
    class Deliver:
        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            task = (payload.get('task') or {}).get('id')
            purpose = payload['delivery']['purpose']
            tokens = self.usage.get((task, purpose), 1)
            model_request_context.get()['record_attempt']({
                'attempt': 1, 'status': 'success', 'http_status': 200, 'duration_ms': 12,
                'usage': {'total_tokens': tokens},
            })
            if purpose == 'task.assigned':
                return tool('submit_result', 'submit', {**submission(self.versions[task]), 'task_id': task})
            if payload.get('review_request'):
                submitted = payload['review_request']['submission']
                return tool('review_result', 'review', {**decision(), 'task_id': task,
                                                       'submission_id': submitted['id']})
            return {'role': 'assistant', 'content': 'Noted'}

    model = Deliver()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        base, lead, owner, reviewer, tokens, goal_id, public_task, public_version = build(client)
        material = publish(client, base, lead, [owner, reviewer], b'private input')
        private_task = register(client, base, lead['member_id'], tokens, goal_id,
                                terms(owner['member_id'], reviewer['member_id'],
                                      input_version_ids=[material['version_id']]))
        private_version = publish(client, base, owner, [lead, reviewer], b'private result')
        model.versions = {public_task: public_version, private_task: private_version}
        model.usage = {(public_task, 'task.assigned'): 7, (public_task, 'task.submitted'): 11,
                       (private_task, 'task.assigned'): 31, (private_task, 'task.submitted'): 53}
        run_until_idle(client, scheduler(client))

        def usage(token):
            rows = report(client, goal_id, token)['latency']['harness']['accepted_task_usage']
            return {row['task_id']: row for row in rows}

        def expected(task, amount):
            return {'task_id': task, 'model_decisions': 1, 'model_attempts': 1,
                    'reported_token_attempts': 1, 'total_reported_tokens': amount}

        operator = report(client, goal_id, OPERATOR)
        assert operator['counts']['accepted_tasks'] == 2
        assert operator['accepted_task_ids'] == operator['task_ids'] == []
        assert client.get(f'{base}/tasks/{public_task}', headers=auth(OPERATOR)).status_code == 404
        assert client.get(f'{base}/tasks/{private_task}', headers=auth(OPERATOR)).status_code == 404
        # The owner sees both executions, and the reviewer sees both private reviews.
        assert usage(tokens[owner['member_id']]) == {
            public_task: expected(public_task, 7), private_task: expected(private_task, 31)}
        assert usage(tokens[reviewer['member_id']]) == {
            public_task: expected(public_task, 11), private_task: expected(private_task, 53)}
        assert usage(OPERATOR) == {public_task: expected(public_task, 7)}
        assert private_task not in json.dumps(operator['latency'])
        assert not {11, 31, 53} & {row.get('usage', {}).get('total_tokens') for row in operator['latency']['attempts']}
        outsider = next(token for member, token in tokens.items()
                        if member not in {lead['member_id'], owner['member_id'], reviewer['member_id']})
        assert usage(outsider) == {}

        ok(terminate(client, base, OPERATOR, goal_id, 1, 'cancelled'))
        assert usage(OPERATOR) == {public_task: expected(public_task, 7)}
