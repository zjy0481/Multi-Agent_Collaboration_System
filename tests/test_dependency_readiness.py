from fastapi.testclient import TestClient
from test_collaboration import app, auth, events, snapshot
from test_delegation import context, terms, ok
from test_task_results import register, publish, submit, submission, review, decision


def recheck_delivery_states(client, task):
    def read():
        db = client.app.state.runtime.db
        event = db.execute("SELECT MAX(seq) FROM delegation_events WHERE json_extract(data, '$.id')=? "
                           "AND seq IN (SELECT seq FROM collaboration_events WHERE type='task.needs_recheck')",
                           (task,)).fetchone()[0]
        return {row['recipient_id']: row['status'] for row in db.execute(
            "SELECT m.recipient_id, d.status FROM delegation_notifications n "
            "JOIN team_messages m ON m.id=n.message_id JOIN message_deliveries d ON d.message_id=m.id "
            "WHERE n.event_id=?", (event,))}
    return client.portal.call(read)


def test_dependencies_release_once_and_already_approved_registers_ready(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lead_id, owner_id, reviewer_id = (m['member_id'] for m in (lead, owner, reviewer))
        first = register(client, base, lead_id, tokens, goal, terms(owner_id, reviewer_id))
        second = register(client, base, lead_id, tokens, goal, terms(owner_id, reviewer_id))
        downstream = register(client, base, lead_id, tokens, goal,
                              terms(reviewer_id, lead_id, dependency_ids=[first, second]))
        def status(task):
            return ok(client.get(f'{base}/tasks/{task}', headers=auth(tokens[lead_id])))['status']
        def notifications():
            return client.portal.call(lambda: client.app.state.runtime.db.execute(
                "SELECT COUNT(*) FROM delegation_events WHERE json_extract(data, '$.id') = ? "
                "AND seq IN (SELECT event_id FROM delegation_notifications WHERE message_id IN "
                "(SELECT message_id FROM message_deliveries WHERE purpose = 'task.ready'))",
                (downstream,)).fetchone()[0])
        assert status(downstream) == 'waiting_dependencies'
        for index, task in enumerate((first, second)):
            artifact = publish(client, base, owner, [lead, reviewer], str(index).encode())
            receipt = ok(submit(client, f'{base}/tasks/{task}', tokens[owner_id], submission(artifact)))
            body = decision()
            ok(review(client, f'{base}/tasks/{task}', tokens[reviewer_id], receipt['submission_id'], body))
            ok(review(client, f'{base}/tasks/{task}', tokens[reviewer_id], receipt['submission_id'], body))
            assert notifications() == index
        assert status(downstream) == 'ready'
        later = register(client, base, lead_id, tokens, goal,
                         terms(reviewer_id, lead_id, dependency_ids=[first, second]))
        assert status(later) == 'ready'


def test_revision_notifies_submitted_and_transitive_accepted_tasks_and_recovery(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer, outsider = others[:3]
        lid, oid, rid, xid = [m['member_id'] for m in (lead, owner, reviewer, outsider)]
        upstream = register(client, base, lid, tokens, goal, terms(oid, rid))
        middle = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[upstream]))
        final = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[middle]))
        def complete(task, content):
            version = publish(client, base, owner, [lead, reviewer], content)
            receipt = ok(submit(client, f'{base}/tasks/{task}', tokens[oid], submission(version)))
            ok(review(client, f'{base}/tasks/{task}', tokens[rid], receipt['submission_id'], decision()))
            return receipt
        complete(upstream, b'up')
        complete(middle, b'middle')
        complete(final, b'final')
        cursors = {who: snapshot(client, base, tokens[who])['cursor'] for who in (oid, rid, xid)}
        register(client, base, lid, tokens, goal, terms(oid, rid, deliverables=['revised']),
                 task_id=upstream, base_revision=1)
        for who in (oid, rid):
            seen = [data['task']['id'] for kind, data, _ in events(client, base, tokens[who], after=cursors[who])
                    if kind == 'task.needs_recheck']
            assert seen.count(middle) == 1 and seen.count(final) == 1
        assert not any(kind == 'task.needs_recheck' for kind, _, _ in
                       events(client, base, tokens[xid], after=cursors[xid]))
        for task in (middle, final):
            assert ok(client.get(f'{base}/tasks/{task}', headers=auth(tokens[oid])))['status'] == 'needs_recheck'
            assert recheck_delivery_states(client, task) == {lid: 'pending', oid: 'completed', rid: 'completed'}
        new = publish(client, base, owner, [lead, reviewer], b'new upstream')
        receipt = ok(submit(client, f'{base}/tasks/{upstream}', tokens[oid], submission(new, 2)))
        body = decision(revision=2)
        approved = ok(review(client, f'{base}/tasks/{upstream}', tokens[rid], receipt['submission_id'], body))
        assert ok(review(client, f'{base}/tasks/{upstream}', tokens[rid], receipt['submission_id'], body)) == approved
        assert ok(client.get(f'{base}/tasks/{middle}', headers=auth(tokens[oid])))['status'] == 'needs_recheck'


def test_pending_submission_recheck_can_be_returned_and_replaced(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = [m['member_id'] for m in (lead, owner, reviewer)]
        upstream = register(client, base, lid, tokens, goal, terms(oid, rid))
        downstream = register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[upstream]))
        up, down = f'{base}/tasks/{upstream}', f'{base}/tasks/{downstream}'
        version = publish(client, base, owner, [lead, reviewer], b'up')
        result = ok(submit(client, up, tokens[oid], submission(version)))
        ok(review(client, up, tokens[rid], result['submission_id'], decision()))
        output = publish(client, base, owner, [lead, reviewer], b'down')
        pending = ok(submit(client, down, tokens[oid], submission(output)))
        cursor = snapshot(client, base, tokens[oid])['cursor']
        register(client, base, lid, tokens, goal, terms(oid, rid, deliverables=['revised']),
                 task_id=upstream, base_revision=1)
        assert sum(kind == 'task.needs_recheck' and data['task']['id'] == downstream
                   for kind, data, _ in events(client, base, tokens[oid], after=cursor)) == 1
        assert recheck_delivery_states(client, downstream) == {lid: 'completed', oid: 'completed', rid: 'pending'}
        assert review(client, down, tokens[rid], pending['submission_id'], decision()).status_code == 409
        ok(review(client, down, tokens[rid], pending['submission_id'], decision('returned')))
        replacement_up = publish(client, base, owner, [lead, reviewer], b'new up', version['artifact_id'])
        newer = ok(submit(client, up, tokens[oid], submission(replacement_up, 2)))
        ok(review(client, up, tokens[rid], newer['submission_id'], decision(revision=2)))
        assert recheck_delivery_states(client, downstream) == {lid: 'completed', oid: 'pending', rid: 'completed'}
        replacement = publish(client, base, owner, [lead, reviewer], b'new down', output['artifact_id'])
        newer = ok(submit(client, down, tokens[oid], submission(replacement)))
        ok(review(client, down, tokens[rid], newer['submission_id'], decision()))
        assert ok(client.get(down, headers=auth(tokens[oid])))['status'] == 'accepted'


def test_pinned_input_notifies_transitive_dependents_without_disclosing_private_tasks(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        upstream_owner, downstream_owner, outsider = others[:3]
        lid, uid, did, xid = [m['member_id'] for m in (lead, upstream_owner, downstream_owner, outsider)]
        upstream = register(client, base, lid, tokens, goal, terms(uid, lid))
        up = f'{base}/tasks/{upstream}'
        old = publish(client, base, upstream_owner, [lead, downstream_owner], b'old')
        first = ok(submit(client, up, tokens[uid], submission(old)))
        ok(review(client, up, tokens[lid], first['submission_id'], decision('returned')))
        pinned = register(client, base, lid, tokens, goal,
                          terms(did, lid, input_version_ids=[old['version_id']]))
        child = register(client, base, lid, tokens, goal, terms(did, lid, dependency_ids=[pinned]))
        for task, content in ((pinned, b'pinned'), (child, b'child')):
            version = publish(client, base, downstream_owner, [lead], content)
            result = ok(submit(client, f'{base}/tasks/{task}', tokens[did], submission(version)))
            ok(review(client, f'{base}/tasks/{task}', tokens[lid], result['submission_id'], decision()))
        assert client.get(f'{base}/tasks/{pinned}', headers=auth(tokens[uid])).status_code == 404
        cursors = {who: snapshot(client, base, tokens[who])['cursor'] for who in (uid, did, lid, xid)}
        new = publish(client, base, upstream_owner, [lead, downstream_owner], b'new', old['artifact_id'])
        ok(submit(client, up, tokens[uid], submission(new)))
        for who in (did, lid):
            seen = [data['task']['id'] for kind, data, _ in events(client, base, tokens[who], after=cursors[who])
                    if kind == 'task.needs_recheck']
            assert seen.count(pinned) == 1 and seen.count(child) == 1
        for who in (uid, xid):
            assert not any(kind == 'task.needs_recheck' for kind, _, _ in
                           events(client, base, tokens[who], after=cursors[who]))
        rows = client.portal.call(lambda: client.app.state.runtime.db.execute(
            "SELECT m.sender_id, m.recipient_id, m.id FROM team_messages m "
            "JOIN message_deliveries d ON d.message_id=m.id WHERE d.purpose='task.needs_recheck'").fetchall())
        assert rows and all(row['sender_id'] != uid and row['recipient_id'] != uid for row in rows)
        for row in rows:
            assert client.get(f"{base}/messages/{row['id']}", headers=auth(tokens[uid])).status_code == 404


def test_unrelated_approval_does_not_recheck_other_dependency_outputs(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = [m['member_id'] for m in (lead, owner, reviewer)]
        source = register(client, base, lid, tokens, goal, terms(oid, rid))
        register(client, base, lid, tokens, goal, terms(oid, rid, dependency_ids=[source]))
        version = publish(client, base, owner, [lead, reviewer], b'source')
        result = ok(submit(client, f'{base}/tasks/{source}', tokens[oid], submission(version)))
        ok(review(client, f'{base}/tasks/{source}', tokens[rid], result['submission_id'], decision()))
        unrelated = register(client, base, lid, tokens, goal, terms(oid, rid))
        version = publish(client, base, owner, [lead, reviewer], b'unrelated')
        result = ok(submit(client, f'{base}/tasks/{unrelated}', tokens[oid], submission(version)))
        service = client.app.state.delegation.results
        original = service.current_acceptance_fact
        calls = []
        def record(team_id, goal_id, task_id):
            calls.append(task_id)
            return original(team_id, goal_id, task_id)
        service.current_acceptance_fact = record
        try:
            ok(review(client, f'{base}/tasks/{unrelated}', tokens[rid], result['submission_id'], decision()))
        finally:
            service.current_acceptance_fact = original
        assert source not in calls


def test_pinned_dependency_revision_and_replacement_do_not_duplicate_notice(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = [m['member_id'] for m in (lead, owner, reviewer)]
        upstream = register(client, base, lid, tokens, goal, terms(oid, rid))
        up = f'{base}/tasks/{upstream}'
        old = publish(client, base, owner, [lead, reviewer], b'old')
        first = ok(submit(client, up, tokens[oid], submission(old)))
        ok(review(client, up, tokens[rid], first['submission_id'], decision()))
        downstream = register(client, base, lid, tokens, goal, terms(
            oid, rid, dependency_ids=[upstream], input_version_ids=[old['version_id']]))
        output = publish(client, base, owner, [lead, reviewer], b'down')
        submitted = ok(submit(client, f'{base}/tasks/{downstream}', tokens[oid], submission(output)))
        ok(review(client, f'{base}/tasks/{downstream}', tokens[rid], submitted['submission_id'], decision()))
        cursor = snapshot(client, base, tokens[oid])['cursor']
        register(client, base, lid, tokens, goal, terms(oid, rid, deliverables=['new']),
                 task_id=upstream, base_revision=1)
        new = publish(client, base, owner, [lead, reviewer], b'new', old['artifact_id'])
        ok(submit(client, up, tokens[oid], submission(new, 2)))
        notices = [data for kind, data, _ in events(client, base, tokens[oid], after=cursor)
                   if kind == 'task.needs_recheck' and data['task']['id'] == downstream]
        assert len(notices) == 1
