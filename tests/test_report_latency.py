"""Execution timings remain scoped and preserve missing historical measurements."""
import asyncio
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from test_collaboration import OPERATOR, send, setup_team
from test_delegation import key
from test_evaluation_reports import report
from test_goal_lifecycle import assignment, goal
from test_scheduler import Sandbox, application, tool, wait_until


def test_report_latency_scope_and_legacy_missing_data(tmp_path):
    class NonzeroCommand(Sandbox):
        def run(self, workspace_id, command, **kwargs):
            return {**super().run(workspace_id, command, **kwargs), "exit_code": 2}

    class Model:
        async def complete(self, messages, tools):
            if messages[-1]['role'] == 'user':
                return tool('run_command', 'timed', {'command': 'private-command-string'})
            return {'role': 'assistant', 'content': 'done'}

    with TestClient(application(tmp_path, Model(), NonzeroCommand())) as client:
        base, lead, others, tokens = setup_team(client)
        source = assignment(client, base, 'Original assignment')
        goal_id = goal(client, base, tokens[lead['member_id']], source)['goal_id']
        private = send(client, base, OPERATOR, request_id=key(), kind='supplement', reply_to=source['message_id'],
                       recipient_id=others[0]['member_id'], text='private-latency-marker')
        def finished():
            return client.portal.call(lambda: client.app.state.runtime.db.execute('''
                SELECT count(*) FROM scheduled_turns s JOIN turns t ON t.id=s.turn_id
                WHERE s.event_id IN (?,?) AND t.status='completed'
            ''', (source['event_id'], private['event_id'])).fetchone()[0]) == 2
        wait_until(finished)
        user = report(client, goal_id, OPERATOR)['latency']
        assert {q['message_id'] for q in user['queue']} == {source['message_id'], private['message_id']}
        assert all(q['seconds'] is not None and q['seconds'] >= 0 for q in user['queue'])
        assert all(x['outcome'] == 'success' for x in user['model_decisions'] + user['tools'])
        assert all(x['exit_code'] == 2 and x['timed_out'] is False for x in user['tools'])
        assert user['model_seconds'] is not None and user['tool_seconds'] is not None
        assert 'private-command-string' not in json.dumps(user) and 'turn_id' not in json.dumps(user)
        lead_view = report(client, goal_id, tokens[lead['member_id']])['latency']
        assert {q['message_id'] for q in lead_view['queue']} == {source['message_id']}
        assert all('turn_id' in q for q in lead_view['queue'])
        def erase_timestamps():
            db = client.app.state.runtime.db
            with db:
                db.execute("DELETE FROM events WHERE type IN ('turn.execution_started','model.timing','tool.timing')")
        client.portal.call(erase_timestamps)
        old = report(client, goal_id, OPERATOR)['latency']
        assert all(q['seconds'] is None for q in old['queue'])
        assert old['model_seconds'] is None and old['tool_seconds'] is None


def test_cancelled_model_records_cancelled_outcome(tmp_path):
    class Model:
        async def complete(self, messages, tools):
            raise asyncio.CancelledError
    with TestClient(application(tmp_path, Model(), Sandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        source = assignment(client, base, 'Original assignment')
        goal_id = goal(client, base, tokens[lead['member_id']], source)['goal_id']
        wait_until(lambda: any(x['outcome'] == 'cancelled' for x in report(client, goal_id, OPERATOR)['latency']['model_decisions']))


def test_timing_write_failure_does_not_fail_a_scheduled_tool_turn(tmp_path, monkeypatch):
    receipts = []

    class Model:
        async def complete(self, messages, tools):
            if messages[-1]['role'] == 'user':
                return tool('list_participants', 'roster-id', {})
            receipts.append(json.loads(messages[-1]['content']))
            return {'role': 'assistant', 'content': 'done'}

    sandbox = Sandbox()
    with TestClient(application(tmp_path, Model(), sandbox)) as client:
        runtime = client.app.state.runtime
        original_event = runtime._event

        def event(turn_id, event_type, **payload):
            if event_type in {'turn.execution_started', 'model.timing', 'tool.timing'}:
                raise sqlite3.OperationalError('timings fixture')
            original_event(turn_id, event_type, **payload)

        monkeypatch.setattr(runtime, '_event', event)
        base, lead, _, tokens = setup_team(client)
        source = assignment(client, base, 'Original assignment')
        goal_id = goal(client, base, tokens[lead['member_id']], source)['goal_id']

        def completed():
            row = runtime.db.execute('''SELECT t.status FROM scheduled_turns s JOIN turns t ON t.id=s.turn_id
                                        WHERE s.event_id=?''', (source['event_id'],)).fetchone()
            return row['status'] if row else None

        wait_until(lambda: client.portal.call(completed) == 'completed')
        assert len(receipts) == 1 and receipts[0]['ok'] and receipts[0]['result']
        assert not sandbox.commands
        latency = report(client, goal_id, OPERATOR)['latency']
        assert latency['queue'][0]['seconds'] is None and latency['model_seconds'] is None
