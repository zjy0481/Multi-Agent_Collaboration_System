import json
import sqlite3
from types import SimpleNamespace

from collaboration_runtime.workflow import activity


def test_terminal_history_is_bounded_sanitized_and_team_scoped():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript('''
        CREATE TABLE members (session_id TEXT, team_id TEXT, role_id TEXT);
        CREATE TABLE work_recovery (session_id TEXT, source_id TEXT, turn_id TEXT,
            state TEXT, reason TEXT, action_key TEXT, updated_at REAL, next_at REAL);
        CREATE TABLE goal_terminal_facts (source_message_id TEXT);
        CREATE TABLE events (turn_id TEXT, type TEXT, payload TEXT, seq INTEGER);
        CREATE TABLE team_goals (id TEXT, source_message_id TEXT, created_at TEXT, status TEXT, team_id TEXT);
        INSERT INTO members VALUES ('s','team','lead'), ('other','other-team','other');
        INSERT INTO work_recovery VALUES ('s','goal','turn','retrying','transient',NULL,1,NULL);
        INSERT INTO work_recovery VALUES ('other','secret','other-turn','retrying','transient',NULL,1,NULL);
        INSERT INTO goal_terminal_facts VALUES ('goal'), ('secret');
        INSERT INTO team_goals VALUES ('g','goal','2026-01-01','completed','team');
    ''')
    for i in range(20):
        db.execute('INSERT INTO events VALUES (?,?,?,?)', ('turn', 'work.transition',
            json.dumps({'reason': 'transient', 'text': 'PRIVATE ERROR'}), i))
    runtime = SimpleNamespace(db=db, model=SimpleNamespace(paused_reason=None))
    result = activity(runtime, 'team', [{'role_id': 'lead', 'status': 'idle'}])
    assert list(result) == ['goal']
    assert len(result['goal']['records']) == 12
    assert 'PRIVATE ERROR' not in json.dumps(result, ensure_ascii=False)
    assert '系统将自动继续' not in json.dumps(result, ensure_ascii=False)


def test_terminal_history_describes_actual_states_without_private_payloads():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript('''
        CREATE TABLE members (session_id TEXT, team_id TEXT, role_id TEXT);
        CREATE TABLE work_recovery (session_id TEXT, source_id TEXT, turn_id TEXT,
            state TEXT, reason TEXT, action_key TEXT, updated_at REAL, next_at REAL);
        CREATE TABLE goal_terminal_facts (source_message_id TEXT);
        CREATE TABLE events (turn_id TEXT, type TEXT, payload TEXT, seq INTEGER);
        CREATE TABLE team_goals (id TEXT, source_message_id TEXT, created_at TEXT, status TEXT, team_id TEXT);
        INSERT INTO members VALUES ('s','team','lead');
        INSERT INTO work_recovery VALUES ('s','cancelled','turn','finished','finished',NULL,1,NULL);
        INSERT INTO goal_terminal_facts VALUES ('cancelled');
    ''')
    for i, reason in enumerate(('queued', 'waiting_human', 'resuming', 'started')):
        db.execute('INSERT INTO events VALUES (?,?,?,?)', ('turn', 'work.transition',
            json.dumps({'reason': reason, 'text': 'PRIVATE'}), i))
    runtime = SimpleNamespace(db=db, model=SimpleNamespace(paused_reason=None))
    records = activity(runtime, 'team', [{'role_id': 'lead', 'status': 'idle'}])['cancelled']['records']
    details = {r['kind']: r['detail'] for r in records}
    assert details['queued'] == '曾保存进度并等待执行。'
    assert details['waiting_human'] == '曾等待答复。'
    assert details['resuming'] == '曾从上次进度继续。'
    assert details['started'] == '曾开始处理任务。'
    assert 'PRIVATE' not in json.dumps(records, ensure_ascii=False)
