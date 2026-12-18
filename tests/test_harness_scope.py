"""Harness regressions for promoted work, closed questions and acceptance clocks."""
from datetime import datetime
import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.model import model_request_context
from test_clarifications import ask, inbox
from test_collaboration import Model, OPERATOR, Sandbox as CollaborationSandbox, auth, events, send, setup_team, snapshot
from test_delegation import key, ok
from test_delivery_priority import scheduler
from test_evaluation_reports import report
from test_goal_lifecycle import assignment, goal, register, terminate
from test_harness_recovery import service, run_until_idle
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import decision, publish, review, submission, submit


def app(path):
    return service(path, Model(), CollaborationSandbox())


def promote(client, base, source):
    return ok(client.post(f"{base}/messages/{source['message_id']}/promote", headers=auth(OPERATOR)))


def scope(client, base, goal_id, source):
    return client.portal.call(client.app.state.goal_lifecycle._scope_objects,
                              base.split('/')[-1], goal_id, source['message_id'])


def test_independent_chat_questions_do_not_move_between_goals(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens = setup_team(client)
        lead_token = tokens[lead['member_id']]
        other_token = tokens[others[0]['member_id']]
        source_a = assignment(client, base, 'A')
        goal_a = goal(client, base, lead_token, source_a)['goal_id']
        source_b = send(client, base, OPERATOR, request_id=key(), text='Independent B')
        result = client.portal.call(client.app.state.collaboration.execute_tool, lead['session_id'],
                                    'ask_human', json.dumps({'request_id': key(), 'private': True,
                                    'source_message_id': source_b['message_id'], 'text': 'Private B question?'}))
        assert result['ok'], result
        question_b = result['result']['question']['question_id']
        scoped = send(client, base, OPERATOR, request_id=key(), text='Explicit work for A', goal_id=goal_a)
        question_a = ask(client, lead, key(), scoped['message_id'], 'Question for A?')['question']['question_id']
        send(client, base, OPERATOR, request_id=key(), reply_to=question_a, text='A answer')

        # B must not be included or closed when A terminates, even while B is waiting.
        ok(terminate(client, base, OPERATOR, goal_a, 1, 'cancelled'))
        frozen_a = report(client, goal_a, OPERATOR)
        assert [wait['question_id'] for wait in frozen_a['human_waits']] == [question_a]
        assert source_b['message_id'] not in scope(client, base, goal_a, source_a)['message_ids']
        assert client.post(f"{base}/messages/{source_b['message_id']}/promote",
                           headers=auth(OPERATOR)).status_code == 409
        answer_b = send(client, base, OPERATOR, request_id=key(), reply_to=question_b, text='B answer')
        assert any(d['message_id'] == answer_b['message_id'] and d['purpose'] == 'clarification.resume'
                   for d in inbox(client, base, lead_token))
        assignment_b = promote(client, base, source_b)
        goal_b = goal(client, base, lead_token, assignment_b)['goal_id']
        ok(terminate(client, base, OPERATOR, goal_b, 1, 'cancelled'))
        assert report(client, goal_a, OPERATOR) == frozen_a
        assert [wait['question_id'] for wait in report(client, goal_b, OPERATOR)['human_waits']] == [question_b]
        assert report(client, goal_b, other_token)['human_waits'] == []
        visible = snapshot(client, base, other_token)
        assert question_b not in {q['question_id'] for q in visible['questions']}
        assert answer_b['message_id'] not in {m['id'] for m in visible['messages']}


def test_promotion_without_questions_retains_original_thread_scope_after_restart(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens = setup_team(client)
        lead_token = tokens[lead['member_id']]
        source_a = assignment(client, base, 'A')
        goal_a = goal(client, base, lead_token, source_a)['goal_id']
        source_b = send(client, base, OPERATOR, request_id=key(), text='Independent B')
        child = send(client, base, lead_token, request_id=key(), text='Discussion of B', reply_to=source_b['message_id'])
        assignment_b = promote(client, base, source_b)
        goal_b = goal(client, base, lead_token, assignment_b)['goal_id']
        assert source_b['message_id'] not in scope(client, base, goal_a, source_a)['message_ids']
        expected = {source_b['message_id'], child['message_id'], assignment_b['message_id']}
        assert expected <= set(scope(client, base, goal_b, assignment_b)['message_ids'])
    with TestClient(app(tmp_path)) as client:
        assert expected <= set(scope(client, base, goal_b, assignment_b)['message_ids'])


def test_promotion_preserves_a_question_already_attributed_by_legacy_data(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, _, tokens = setup_team(client)
        lead_token = tokens[lead['member_id']]
        source_a = assignment(client, base, 'A')
        goal_a = goal(client, base, lead_token, source_a)['goal_id']
        source_b = send(client, base, OPERATOR, request_id=key(), text='Independent B')
        question = ask(client, lead, key(), source_b['message_id'], 'Historical question?')['question']['question_id']

        # Represent a persisted question written by the pre-fix active-goal fallback.
        def legacy_attribution():
            db = client.app.state.collaboration.db
            with db:
                db.execute('UPDATE human_questions SET goal_id=? WHERE question_id=?', (goal_a, question))

        client.portal.call(legacy_attribution)
        answer = send(client, base, OPERATOR, request_id=key(), reply_to=question, text='Historical answer')
        ok(terminate(client, base, OPERATOR, goal_a, 1, 'cancelled'))
        frozen = report(client, goal_a, OPERATOR)
        assert [wait['question_id'] for wait in frozen['human_waits']] == [question]
        assignment_b = promote(client, base, source_b)
        goal_b = goal(client, base, lead_token, assignment_b)['goal_id']
        assert report(client, goal_a, OPERATOR) == frozen
        assert report(client, goal_b, OPERATOR)['human_waits'] == []
        assert source_b['message_id'] not in scope(client, base, goal_a, source_a)['message_ids']
        assert question not in scope(client, base, goal_b, assignment_b)['message_ids']

        def prior_clarifications():
            collaboration = client.app.state.collaboration
            actor = collaboration.auth.member(lead['session_id'])
            return collaboration._promotion_context(actor, assignment_b['message_id'])['prior_clarifications']

        assert not {question, answer['message_id']} & {m['id'] for m in client.portal.call(prior_clarifications)}


def test_terminal_legacy_attribution_preserves_recorded_execution_after_promotion(tmp_path):
    class Clarify:
        async def complete(self, messages, tools):
            payload = current_delivery(messages)
            model_request_context.get()['record_attempt']({
                'attempt': 1, 'status': 'success', 'http_status': 200, 'duration_ms': 12,
                'usage': {'total_tokens': 17},
            })
            message = payload['message']
            if message['text'] in {'Independent B', 'B child before promotion'} and message['kind'] == 'chat':
                return tool('ask_human', 'legacy-question', {
                    'request_id': key(), 'source_message_id': message['id'],
                    'text': 'Historical question?', 'private': True,
                })
            return {'role': 'assistant', 'content': 'Noted'}

    with TestClient(service(tmp_path, Clarify(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        lead_token = tokens[lead['member_id']]
        child_token = tokens[others[0]['member_id']]
        outsider_token = tokens[others[1]['member_id']]
        source_a = assignment(client, base, 'A')
        goal_a = goal(client, base, lead_token, source_a)['goal_id']
        source_b = send(client, base, OPERATOR, request_id=key(), text='Independent B')
        child_b = send(client, base, OPERATOR, request_id=key(), text='B child before promotion',
                       reply_to=source_b['message_id'], mentions=[others[0]['member_id']])
        queue = scheduler(client)
        run_until_idle(client, queue)
        question, = [q for q in snapshot(client, base, OPERATOR)['questions']
                     if q['source_message_id'] == source_b['message_id']]
        child_question, = [q for q in snapshot(client, base, OPERATOR)['questions']
                           if q['source_message_id'] == child_b['message_id']]

        # Reproduce the old writer's attribution using isolated historical data.
        def legacy_attribution():
            with queue.db:
                queue.db.execute('UPDATE human_questions SET goal_id=? WHERE question_id=?',
                                 (goal_a, question['question_id']))

        client.portal.call(legacy_attribution)
        send(client, base, OPERATOR, request_id=key(), reply_to=question['question_id'], text='Historical answer')
        child_answer = send(client, base, OPERATOR, request_id=key(), reply_to=child_question['question_id'],
                            text='Independent child answer')
        run_until_idle(client, queue)
        ok(terminate(client, base, OPERATOR, goal_a, 1, 'cancelled'))
        before = {token: report(client, goal_a, token)
                  for token in (OPERATOR, lead_token, child_token, outsider_token)}
        for token in (OPERATOR, lead_token):
            latency = before[token]['latency']
            assert any(row['message_id'] == source_b['message_id'] and row['seconds'] is not None
                       for row in latency['queue'])
            assert any(row['message_id'] == source_b['message_id'] for row in latency['model_decisions'])
            assert any(row['message_id'] == source_b['message_id'] and row['usage']['total_tokens'] == 17
                       for row in latency['attempts'])
        assert before[outsider_token]['latency']['attempts'] == []
        assert before[outsider_token]['human_waits'] == []
        # An unassigned child thread also belonged to the historical execution
        # scope via B's original message. Its later promotion must not erase it.
        for token in (OPERATOR, child_token):
            assert any(row['message_id'] == child_answer['message_id']
                       for row in before[token]['latency']['model_decisions'])
        stored_terminal = client.portal.call(lambda: dict(queue.db.execute(
            'SELECT * FROM goal_terminal_facts WHERE goal_id=?', (goal_a,)).fetchone()))

        assignment_b = promote(client, base, source_b)
        goal_b = goal(client, base, lead_token, assignment_b)['goal_id']
        late_reply = send(client, base, OPERATOR, request_id=key(), text='B reply after promotion',
                          reply_to=source_b['message_id'])
        run_until_idle(client, queue)
        assert any(row['message_id'] == late_reply['message_id']
                   for row in report(client, goal_b, OPERATOR)['latency']['model_decisions'])
        for token, original in before.items():
            assert report(client, goal_a, token) == original
        assert [wait['question_id'] for wait in report(client, goal_b, OPERATOR)['human_waits']] == [
            child_question['question_id']]
        assert source_b['message_id'] not in scope(client, base, goal_a, source_a)['message_ids']
        assert source_b['message_id'] in scope(client, base, goal_b, assignment_b)['message_ids']
        assert client.portal.call(lambda: dict(queue.db.execute(
            'SELECT * FROM goal_terminal_facts WHERE goal_id=?', (goal_a,)).fetchone())) == stored_terminal

    with TestClient(service(tmp_path, Clarify(), Sandbox())) as client:
        for token, original in before.items():
            assert report(client, goal_a, token) == original


def test_promotion_waits_for_nested_questions_but_not_explicit_other_goal(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, _, tokens = setup_team(client)
        lead_token = tokens[lead['member_id']]
        source_a = assignment(client, base, 'A')
        goal_a = goal(client, base, lead_token, source_a)['goal_id']
        source_b = send(client, base, OPERATOR, request_id=key(), text='Independent B')
        scoped_a = send(client, base, OPERATOR, request_id=key(), text='A related reply',
                        goal_id=goal_a, reply_to=source_b['message_id'])
        question_a = ask(client, lead, key(), scoped_a['message_id'], 'A question?')['question']['question_id']
        child = send(client, base, OPERATOR, request_id=key(), text='B detail', reply_to=source_b['message_id'])
        grandchild = send(client, base, OPERATOR, request_id=key(), text='B more detail', reply_to=child['message_id'])
        question_b = ask(client, lead, key(), grandchild['message_id'], 'B question?')['question']['question_id']
        path = f"{base}/messages/{source_b['message_id']}/promote"
        assert client.post(path, headers=auth(OPERATOR)).status_code == 409
        activity = ok(client.get(f'{base}/activity', headers=auth(OPERATOR)))
        assert source_b['message_id'] not in activity.get('promotable', [])

        answer = send(client, base, OPERATOR, request_id=key(), reply_to=question_b, text='B answer')
        activity = ok(client.get(f'{base}/activity', headers=auth(OPERATOR)))
        assert source_b['message_id'] in activity['promotable']
        assignment_b = promote(client, base, source_b)
        goal_b = goal(client, base, lead_token, assignment_b)['goal_id']
        assert [wait['question_id'] for wait in report(client, goal_a, OPERATOR)['human_waits']] == [question_a]
        assert [wait['question_id'] for wait in report(client, goal_b, OPERATOR)['human_waits']] == [question_b]
        assert answer['message_id'] in scope(client, base, goal_b, assignment_b)['message_ids']


def test_explicit_goal_reply_keeps_its_question_when_parent_chat_is_promoted(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, _, tokens = setup_team(client)
        lead_token = tokens[lead['member_id']]
        source_a = assignment(client, base, 'A')
        goal_a = goal(client, base, lead_token, source_a)['goal_id']
        source_b = send(client, base, OPERATOR, request_id=key(), text='Independent B')
        scoped_a = send(client, base, OPERATOR, request_id=key(), text='A-related reply to B',
                        goal_id=goal_a, reply_to=source_b['message_id'])
        question_a = ask(client, lead, key(), scoped_a['message_id'], 'A question?')['question']['question_id']
        assignment_b = promote(client, base, source_b)
        goal_b = goal(client, base, lead_token, assignment_b)['goal_id']
        assert [wait['question_id'] for wait in report(client, goal_a, OPERATOR)['human_waits']] == [question_a]
        assert report(client, goal_b, OPERATOR)['human_waits'] == []
        assert not {question_a, scoped_a['message_id']} & set(scope(client, base, goal_b, assignment_b)['message_ids'])


def test_visible_questions_include_closed_timestamp_in_snapshot_and_sse(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens = setup_team(client)
        token = tokens[others[0]['member_id']]
        stranger = tokens[others[1]['member_id']]
        source = assignment(client, base, 'A')
        goal_id = goal(client, base, tokens[lead['member_id']], source)['goal_id']
        creation_cursor = snapshot(client, base, OPERATOR)['cursor']
        stranger_cursor = snapshot(client, base, stranger)['cursor']
        work = send(client, base, OPERATOR, request_id=key(), text='Private work', goal_id=goal_id,
                    recipient_id=others[0]['member_id'])
        question_id = ask(client, others[0], key(), work['message_id'], 'Business question?')['question']['question_id']
        current = snapshot(client, base, OPERATOR)
        question, = [q for q in current['questions'] if q['question_id'] == question_id]
        assert 'closed_at' in question and question['closed_at'] is None
        before = events(client, base, OPERATOR, after=creation_cursor)
        question_event, = [data['question'] for _, data, _ in before
                           if data.get('question', {}).get('question_id') == question_id]
        assert 'closed_at' in question_event and question_event['closed_at'] is None

        closure_cursor = snapshot(client, base, token)['cursor']
        ok(terminate(client, base, OPERATOR, goal_id, 1, 'cancelled'))
        after = snapshot(client, base, token)
        question, = [q for q in after['questions'] if q['question_id'] == question_id]
        assert question['closed_at'] is not None and question['answer_message_id'] is None
        closed_event, = [data['question'] for kind, data, _ in events(client, base, token, after=closure_cursor)
                         if kind == 'question.closed' and data.get('question', {}).get('question_id') == question_id]
        assert closed_event['closed_at'] == question['closed_at']
        assert question_id not in {q['question_id'] for q in snapshot(client, base, stranger)['questions']}
        assert not any(data.get('question', {}).get('question_id') == question_id
                       for _, data, _ in events(client, base, stranger, after=stranger_cursor))


def test_first_acceptance_clock_excludes_return_and_respects_task_visibility(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens = setup_team(client)
        owner, reviewer, outsider = others[:3]
        lead_id = lead['member_id']
        source = assignment(client, base, 'Review v1 then v2')
        goal_id = goal(client, base, tokens[lead_id], source)['goal_id']
        task = register(client, base, lead_id, tokens, goal_id, owner['member_id'], reviewer['member_id'])
        endpoint = f'{base}/tasks/{task}'
        v1 = publish(client, base, owner, [lead, reviewer], b'v1')
        submitted = ok(submit(client, endpoint, tokens[owner['member_id']], submission(v1)))
        ok(review(client, endpoint, tokens[reviewer['member_id']], submitted['submission_id'], decision('returned')))
        returned = report(client, goal_id, OPERATOR)
        assert returned['time_to_first_submission_seconds'] is not None
        assert 'time_to_first_acceptance_seconds' in returned and returned['time_to_first_acceptance_seconds'] is None
        v2 = publish(client, base, owner, [lead, reviewer], b'v2', v1['artifact_id'])
        submitted = ok(submit(client, endpoint, tokens[owner['member_id']], submission(v2)))
        ok(review(client, endpoint, tokens[reviewer['member_id']], submitted['submission_id'], decision()))
        task_view = ok(client.get(endpoint, headers=auth(tokens[owner['member_id']])))
        approval = task_view['result']['submissions'][1]['review']
        assert approval['decision'] == 'approved'
        expected = (datetime.fromisoformat(approval['created_at']) - datetime.fromisoformat(returned['assigned_at'])).total_seconds()
        visible = report(client, goal_id, tokens[owner['member_id']])
        assert visible['time_to_first_acceptance_seconds'] == expected > returned['time_to_first_submission_seconds']
        assert report(client, goal_id, OPERATOR)['time_to_first_acceptance_seconds'] == expected
        assert report(client, goal_id, tokens[outsider['member_id']])['time_to_first_acceptance_seconds'] is None
        ok(terminate(client, base, OPERATOR, goal_id, 1, 'cancelled'))
        assert report(client, goal_id, OPERATOR)['time_to_first_acceptance_seconds'] == expected


def test_promoted_child_thread_with_legacy_question_is_not_a_terminal_scope_entry(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens = setup_team(client)
        lead_token = tokens[lead['member_id']]
        asker = others[0]
        source_a = assignment(client, base, 'A')
        goal_a = goal(client, base, lead_token, source_a)['goal_id']
        source_b = send(client, base, OPERATOR, request_id=key(), text='Independent B')
        child = send(client, base, OPERATOR, request_id=key(), text='Child of B',
                     reply_to=source_b['message_id'], mentions=[asker['member_id']])
        question = ask(client, asker, key(), child['message_id'],
                       'Legacy child question?')['question']['question_id']

        def legacy_attribution():
            with client.app.state.collaboration.db as db:
                db.execute('UPDATE human_questions SET goal_id=? WHERE question_id=?', (goal_a, question))

        client.portal.call(legacy_attribution)
        answer = send(client, base, OPERATOR, request_id=key(), reply_to=question, text='Legacy child answer')
        ok(terminate(client, base, OPERATOR, goal_a, 1, 'cancelled'))
        frozen_a = report(client, goal_a, OPERATOR)
        assert [wait['question_id'] for wait in frozen_a['human_waits']] == [question]

        assignment_b = promote(client, base, source_b)
        goal_b = goal(client, base, lead_token, assignment_b)['goal_id']
        late_reply = send(client, base, OPERATOR, request_id=key(), text='Explicit B reply',
                          reply_to=child['message_id'], goal_id=goal_b)
        assert report(client, goal_a, OPERATOR) == frozen_a
        assert report(client, goal_b, OPERATOR)['human_waits'] == []
        a_scope = set(scope(client, base, goal_a, source_a)['message_ids'])
        b_scope = set(scope(client, base, goal_b, assignment_b)['message_ids'])
        assert {question, answer['message_id']} <= a_scope
        assert not {source_b['message_id'], child['message_id'], late_reply['message_id']} & a_scope
        assert {source_b['message_id'], child['message_id'], late_reply['message_id']} <= b_scope
        assert not {question, answer['message_id']} & b_scope

        def resolve(message_id):
            return client.app.state.collaboration.goal_for_message(base.split('/')[-1], message_id)

        assert client.portal.call(resolve, child['message_id']) == goal_b
        assert client.portal.call(resolve, late_reply['message_id']) == goal_b


def test_promoted_child_thread_replies_stay_with_new_goal_when_old_goal_closes(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens = setup_team(client)
        lead_token = tokens[lead['member_id']]
        asker = others[0]
        source_a = assignment(client, base, 'A')
        goal_a = goal(client, base, lead_token, source_a)['goal_id']
        source_b = send(client, base, OPERATOR, request_id=key(), text='Independent B')
        child = send(client, base, OPERATOR, request_id=key(), text='Child of B',
                     reply_to=source_b['message_id'], mentions=[asker['member_id']])
        question = ask(client, asker, key(), child['message_id'],
                       'Legacy nested question?')['question']['question_id']

        def legacy_attribution():
            with client.app.state.collaboration.db as db:
                db.execute('UPDATE human_questions SET goal_id=? WHERE question_id=?', (goal_a, question))

        client.portal.call(legacy_attribution)
        answer = send(client, base, OPERATOR, request_id=key(), reply_to=question, text='Legacy nested answer')
        assignment_b = promote(client, base, source_b)
        goal_b = goal(client, base, lead_token, assignment_b)['goal_id']
        ordinary = send(client, base, OPERATOR, request_id=key(), text='Ordinary B follow-up',
                        reply_to=child['message_id'], mentions=[asker['member_id']])
        explicit = send(client, base, OPERATOR, request_id=key(), text='Explicit B follow-up',
                        reply_to=child['message_id'], goal_id=goal_b, mentions=[lead['member_id']])

        def resolve(message_id):
            return client.app.state.collaboration.goal_for_message(base.split('/')[-1], message_id)

        assert client.portal.call(resolve, child['message_id']) == goal_b
        assert client.portal.call(resolve, ordinary['message_id']) == goal_b
        a_scope = set(scope(client, base, goal_a, source_a)['message_ids'])
        assert {question, answer['message_id']} <= a_scope
        assert not {child['message_id'], ordinary['message_id'], explicit['message_id']} & a_scope

        ok(terminate(client, base, OPERATOR, goal_a, 1, 'cancelled'))

        def delivery_statuses():
            db = client.app.state.collaboration.db
            return dict(db.execute('SELECT message_id, status FROM message_deliveries WHERE message_id IN (?, ?)',
                                   (ordinary['message_id'], explicit['message_id'])).fetchall())

        assert client.portal.call(delivery_statuses) == {
            ordinary['message_id']: 'pending', explicit['message_id']: 'pending'}
        after = send(client, base, OPERATOR, request_id=key(), text='Reply to B after A ended',
                     reply_to=child['message_id'], goal_id=goal_b, mentions=[lead['member_id']])
        assert client.portal.call(resolve, after['message_id']) == goal_b
        a_scope = set(scope(client, base, goal_a, source_a)['message_ids'])
        assert not {child['message_id'], ordinary['message_id'], explicit['message_id'], after['message_id']} & a_scope
        b_scope = set(scope(client, base, goal_b, assignment_b)['message_ids'])
        assert {source_b['message_id'], child['message_id'], ordinary['message_id']} <= b_scope
        assert not {question, answer['message_id']} & b_scope
        assert [wait['question_id'] for wait in report(client, goal_a, OPERATOR)['human_waits']] == [question]
        assert report(client, goal_b, OPERATOR)['human_waits'] == []
        terminal_event = report(client, goal_a, OPERATOR)['terminal']['event_id']

        def historical_scope():
            return client.app.state.goal_lifecycle._scope_objects(
                base.split('/')[-1], goal_a, source_a['message_id'], report_event_id=terminal_event)

        historical = set(client.portal.call(historical_scope)['message_ids'])
        assert {question, answer['message_id'], child['message_id']} <= historical
        assert not {ordinary['message_id'], explicit['message_id'], after['message_id']} & historical


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("when", ["before_promotion", "claimed", "after_promotion", "after_terminal"])
def test_historical_child_work_is_attributed_at_claim_and_execution(tmp_path, when, legacy):
    class Reporter:
        async def complete(self, messages, tools):
            model_request_context.get()['record_attempt']({
                'attempt': 1, 'status': 'success', 'http_status': 200, 'duration_ms': 12,
                'usage': {'total_tokens': 17},
            })
            return {'role': 'assistant', 'content': 'Noted'}

    with TestClient(service(tmp_path, Reporter(), Sandbox())) as client:
        base, lead, others, tokens = setup_team(client)
        lead_token = tokens[lead['member_id']]
        asker, worker = others[:2]
        queue = scheduler(client)
        source_a = assignment(client, base, 'A')
        goal_a = goal(client, base, lead_token, source_a)['goal_id']
        source_b = send(client, base, OPERATOR, request_id=key(), text='B')
        child = send(client, base, OPERATOR, request_id=key(), text='Child of B', reply_to=source_b['message_id'],
                     mentions=[asker['member_id'], worker['member_id']])
        question = ask(client, asker, key(), child['message_id'], 'Which version?')['question']['question_id']

        def old_attribution():
            with queue.db:
                queue.db.execute('UPDATE human_questions SET goal_id=? WHERE question_id=?', (goal_a, question))

        client.portal.call(old_attribution)
        send(client, base, OPERATOR, request_id=key(), reply_to=question, text='Current')
        async def execute(job):
            queue.runtime.launch(*job)
            await queue.runtime.active[job[0]].task

        async def claim_child():
            for _ in range(12):
                job = queue._claim_one()
                assert job is not None
                if (job[0] == worker['session_id'] and
                        queue.runtime.recovery.scheduled(job[1])['message_id'] == child['message_id']):
                    return job
                await execute(job)
            pytest.fail('Child message was not delivered to the second member')

        if when == 'before_promotion':
            run_until_idle(client, queue)
        held = client.portal.call(claim_child) if when == 'claimed' else None
        assignment_b = promote(client, base, source_b)
        goal_b = goal(client, base, lead_token, assignment_b)['goal_id']
        if when == 'after_promotion':
            run_until_idle(client, queue)
        ok(terminate(client, base, OPERATOR, goal_a, 1, 'cancelled'))
        if legacy:
            def old_report():
                with queue.db:
                    queue.db.execute("DELETE FROM report_execution_limits")
            client.portal.call(old_report)
        frozen = report(client, goal_a, OPERATOR)
        if held:
            client.portal.call(execute, held)
        run_until_idle(client, queue)
        assert report(client, goal_a, OPERATOR) == frozen

        def child_rows(data, name):
            return [row for row in data['latency'][name] if row['message_id'] == child['message_id']
                    and row.get('member_id') == worker['member_id']]

        if when == 'claimed' and not legacy:
            # The claim was real, but execution and all its cost came later.
            assert [item['seconds'] for item in child_rows(frozen, 'queue')] == [None]
        else:
            assert len(child_rows(frozen, 'queue')) == int(when == 'before_promotion')
        for section in ('model_decisions', 'attempts'):
            assert len(child_rows(frozen, section)) == int(when == 'before_promotion')
        if when != 'before_promotion':
            after = report(client, goal_b, OPERATOR)
            assert len(child_rows(after, 'queue')) == 1
            assert [r['usage']['total_tokens'] for r in child_rows(after, 'attempts')] == [17]
