"""A quiet active goal needs a coordinator, never a second concurrent worker."""

import json

from fastapi.testclient import TestClient

from collaboration_runtime.goal_budget import record_pause
from test_delivery_priority import run_one
from test_harness_recovery import Sandbox, build, scheduler, service
from test_scheduler import current_delivery


def quiet_fixture(client):
    _, lead, _, _, _, goal, task, _ = build(client)
    queue = scheduler(client)

    def finish_notices():
        # Simulate an old runtime which consumed every delivery without
        # leaving a live action. Normal per-task repair runs before idle repair.
        with queue.db:
            queue.db.execute("UPDATE message_deliveries SET status='completed'")
            queue.db.execute("""INSERT OR IGNORE INTO consumed_notices
                SELECT event_id,session_id,purpose FROM message_deliveries""")
        return queue.db.execute("SELECT source_message_id FROM team_goals WHERE id=?", (goal,)).fetchone()[0]
    source = client.portal.call(finish_notices)
    return queue, lead, goal, task, source


def scan(queue, now):
    with queue.db:
        queue.runtime.recovery.idle.repair(now=now)
        return [dict(r) for r in queue.db.execute("SELECT * FROM message_deliveries WHERE purpose='goal.plan'")]


def test_stalled_goal_reaches_lead_once_and_survives_restart(tmp_path):
    class Model:
        calls = []

        async def complete(self, messages, tools):
            self.calls.append((current_delivery(messages), {t['function']['name'] for t in tools}))
            return {"role": "assistant", "content": "Noted"}

    model = Model()
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue, lead, goal, task, source = quiet_fixture(client)
        assert not client.portal.call(scan, queue, 0)
        notices = client.portal.call(scan, queue, 60)
        assert len(notices) == 1
        assert (notices[0]['session_id'], notices[0]['message_id']) == (lead['session_id'], source)
    with TestClient(service(tmp_path, model, Sandbox())) as client:
        queue = scheduler(client)
        client.portal.call(run_one, queue)
        payload, names = model.calls[0]
        assert payload['plan_action']['idle_tasks'][0]['task_id'] == task
        assert payload['plan_action']['goal_id'] == goal
        assert 'check_task_handoff' in names and 'review_result' not in names
        assert 'check_task_handoff' in json.dumps(payload['platform_guidance'])
        assert len(client.portal.call(scan, queue, 120)) == 1


def test_outstanding_work_or_closed_goal_never_triggers_idle_repair(tmp_path):
    with TestClient(service(tmp_path, object(), Sandbox())) as client:
        queue, _, goal, _, source = quiet_fixture(client)

        def check():
            for state in ('pending', 'running', 'waiting_human', 'waiting_approval', 'needs_reconciliation'):
                queue.db.execute("UPDATE message_deliveries SET status=? WHERE message_id=?", (state, source))
                assert not scan(queue, 0) and not scan(queue, 60)
            queue.db.execute("UPDATE message_deliveries SET status='completed'")
            assert not scan(queue, 65)
            queue.db.execute("UPDATE team_goals SET status='queued' WHERE id=?", (goal,))
            assert not scan(queue, 130)
            queue.db.execute("UPDATE team_goals SET status='failed' WHERE id=?", (goal,))
            assert not scan(queue, 200)
        client.portal.call(check)


def test_pending_idle_notice_rechecks_before_claim(tmp_path):
    with TestClient(service(tmp_path, object(), Sandbox())) as client:
        queue, lead, _, _, _ = quiet_fixture(client)

        def check():
            scan(queue, 0)
            notice, = scan(queue, 60)
            actor = queue.runtime.collaboration.auth.member(lead['session_id'])
            payload = queue.runtime.collaboration.execution_input(dict(notice, team_id=actor.team_id), actor)
            queue.db.execute("UPDATE message_deliveries SET status='pending' WHERE purpose='task.assigned'")
            assert queue.runtime.recovery.prepare(notice, payload, actor) is False
            queue.db.execute("UPDATE message_deliveries SET status='completed'")
            scan(queue, 80)
            pending = [row for row in scan(queue, 150) if row['status'] == 'pending']
            assert len(pending) == 1 and pending[0]['event_id'] != notice['event_id']
        client.portal.call(check)


def test_scheduled_recovery_and_budget_pause_are_not_stalls(tmp_path):
    with TestClient(service(tmp_path, object(), Sandbox())) as client:
        queue, lead, _, _, source = quiet_fixture(client)

        def check():
            db = queue.db
            team = db.execute("SELECT team_id FROM team_messages WHERE id=?", (source,)).fetchone()[0]
            record_pause(db, team, source, "token_limit")
            assert not scan(queue, 0) and not scan(queue, 60)
            db.execute("UPDATE goal_budget_pauses SET decision='continue'")
            session = lead['session_id']
            turn = queue.runtime.create_turn(session, '{}')
            db.execute("UPDATE turns SET status='failed' WHERE id=?", (turn,))
            db.execute("""INSERT INTO work_recovery
                (turn_id,source_id,session_id,generation,attempts,state,reason,next_at,updated_at,action_key)
                VALUES(?,?,?,1,1,'retrying','transient',9999999999,0,'[]')""", (turn, source, session))
            assert not scan(queue, 100) and not scan(queue, 160)
            for state, reason in [('waiting_environment','browser'), ('waiting_approval','approval'),
                                  ('blocked','uncertain'), ('blocked','exhausted')]:
                db.execute("UPDATE work_recovery SET state=?, reason=?, next_at=NULL", (state, reason))
                assert not scan(queue, 200) and not scan(queue, 260)
            # A plain failed action without scheduled recovery still needs a coordinator.
            db.execute("UPDATE work_recovery SET state='blocked',reason='blocked'")
            assert not scan(queue, 300)
            assert len(scan(queue, 330)) == 1
        client.portal.call(check)
