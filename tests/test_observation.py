"""Operator-only observation never grants access to the ordinary chat or artifact APIs."""

import json
import sqlite3
from functools import partial

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.api import create_app
from test_collaboration import OPERATOR, Model, Sandbox, app, auth, bootstrap, events, send, setup_team, snapshot
from test_delegation import action, context, create, key, ok, terms
from test_forks import fork_delivery, post_fork_delivery
from test_task_results import decision, publish, register, review, submission, submit


def observe(client, base, **params):
    return ok(client.get(base + "/observation", headers=auth(OPERATOR), params=params))


def change(client, base, mode, revision):
    return ok(client.put(base + "/observation", headers=auth(OPERATOR),
                         json={"mode": mode, "expected_revision": revision}))


def test_opt_in_boundary_and_exclusive_operator_access(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens = setup_team(client)
        a, b = [m["member_id"] for m in others[:2]]
        original = send(client, base, tokens[a], request_id=key(), recipient_id=b, text="before opt-in")
        start = observe(client, base)
        assert start["mode"] == "off" and not start["items"]
        for headers, status in [({}, 401), (auth(tokens[a]), 403), (auth(tokens[lead["member_id"]]), 403)]:
            url = base + "/observation"
            assert client.get(url, headers=headers).status_code == status
            assert client.put(url, json={"mode": "all", "expected_revision": 0}, headers=headers).status_code == status
            assert client.get(url + "/events?follow=false", headers=headers).status_code == status
        change(client, base, "future", start["revision"])
        assert client.put(base + "/observation", headers=auth(OPERATOR),
                          json={"mode": "all", "expected_revision": start["revision"]}).status_code == 409
        second = send(client, base, tokens[b], request_id=key(), recipient_id=a,
                      reply_to=original["message_id"], text="after opt-in")
        send(client, base, tokens[a], request_id=key(), text="a group message")
        send(client, base, OPERATOR, request_id=key(), recipient_id=a, text="user private")
        send(client, base, tokens[b], request_id=key(), recipient_id="local-operator", text="to user")
        current = observe(client, base, before=10**9)
        assert [m["text"] for m in current["items"]] == ["after opt-in"]
        assert original["message_id"] not in json.dumps(current)
        assert current["items"][0]["sender_id"] == b and current["items"][0]["recipient_id"] == a
        for reader in (OPERATOR, tokens[others[2]["member_id"]], tokens[lead["member_id"]]):
            visible = snapshot(client, base, reader)["messages"]
            assert second["message_id"] not in {m["id"] for m in visible}
            assert client.get(base + "/messages/" + second["message_id"], headers=auth(reader)).status_code == 404
        assert client.post(base + "/messages", headers=auth(OPERATOR), json={
            "request_id": key(), "text": "answer", "reply_to": second["message_id"]}).status_code == 404
        change(client, base, "all", current["revision"])
    with TestClient(app(tmp_path)) as client:
        history = observe(client, base)
        assert [m["text"] for m in history["items"]] == ["before opt-in", "after opt-in"]
        assert history["items"][1]["reply_to"] == original["message_id"]
        change(client, base, "off", history["revision"])
        assert observe(client, base)["items"] == []


def test_scoped_stream_replay_revocation_and_pagination(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, _, others, tokens = setup_team(client)
        a, b = [m["member_id"] for m in others[:2]]
        change(client, base, "future", 0)
        initial = observe(client, base)
        stream = base + "/observation"
        ordinary = snapshot(client, base, OPERATOR)["cursor"]
        for text in ("one", "two", "three"):
            send(client, base, tokens[a], request_id=key(), recipient_id=b, text=text, kind="progress")
        assert events(client, base, OPERATOR, after=ordinary) == []
        batch = events(client, stream, OPERATOR, after=initial["cursor"])
        assert [entry["text"] for event, data, _ in batch if event == "observation.batch"
                for entry in data["items"]] == ["one", "two", "three"]
        assert events(client, stream, OPERATOR, after=initial["cursor"], last=batch[-1][2]) == []
        assert events(client, stream, OPERATOR, after=ordinary)[0][0] == "stream.reset"
        assert events(client, base, OPERATOR, after=initial["cursor"])[0][0] == "stream.reset"
        latest = observe(client, base, limit=2)
        assert [m["text"] for m in latest["items"]] == ["two", "three"]
        earlier = observe(client, base, before=latest["before"], limit=2)
        assert [m["text"] for m in earlier["items"]] == ["one"] and earlier["before"] is None
        change(client, base, "off", latest["revision"])
        hidden = events(client, stream, OPERATOR, after=initial["cursor"])
        assert [kind for kind, *_ in hidden] == ["stream.reset"]
        change(client, base, "future", observe(client, base)["revision"])
        assert observe(client, base)["items"] == []
        assert events(client, stream, OPERATOR, after=initial["cursor"])[0][0] == "stream.reset"


def test_project_one_event_per_decision_without_private_task_data(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        owner, reviewer = others[:2]
        lid, oid, rid = [m["member_id"] for m in (lead, owner, reviewer)]
        task = register(client, base, lid, tokens, goal, terms(oid, rid, deliverables=["private work"]))
        version = publish(client, base, owner, [lead, reviewer], b"unshared file")
        endpoint = f"{base}/tasks/{task}"
        result = ok(submit(client, endpoint, tokens[oid], submission(version)))
        ok(review(client, endpoint, tokens[rid], result["submission_id"], decision("returned")))
        change(client, base, "all", 0)
        items = observe(client, base)["items"]
        assert [item["type"] for item in items] == [
            "proposal.created", "proposal.confirmed", "proposal.confirmed", "proposal.confirmed",
            "task.assigned", "task.submitted", "task.returned",
        ]
        assert {i["actor_id"] for i in items if i["type"] == "proposal.confirmed"} == {lid, oid, rid}
        assert all(item["created_at"] and item["goal_id"] == goal for item in items)
        assert items[-1]["task_id"] == task and items[-1]["actor_id"] == rid
        assert items[-2]["actor_id"] == oid
        for private in ("private work", "result.txt", version["version_id"], "Observed check output",
                        "deterministic check output", "terms", "session_id", "notification_message_ids"):
            assert private not in json.dumps(items)
        assert client.get(endpoint, headers=auth(OPERATOR)).status_code == 404


def test_new_team_can_opt_in_atomically_without_reset_on_replay(tmp_path):
    with TestClient(app(tmp_path), headers=auth(OPERATOR)) as client:
        payload = {"request_id": "create", "roles": [{"role_id": "lead", "name": "主管", "prompt": "协调"}],
                   "observe_collaboration": True}
        team = ok(client.post("/v1/teams", json=payload))
        base = "/v1/teams/" + team["team_id"]
        page = observe(client, base)
        assert page["mode"] == "all"
        change(client, base, "off", page["revision"])
        assert ok(client.post("/v1/teams", json=payload)) == team
        assert observe(client, base)["mode"] == "off"
        assert client.post("/v1/teams", json={**payload, "observe_collaboration": False}).status_code == 409


def test_assistant_messages_never_enter_the_observation_feed(fork_delivery):
    client, runtime, _, _, _, base, _, contact, _, _, _, _, helper, artifact, _ = fork_delivery
    change(client, base, "all", 0)
    initial = observe(client, base)
    assert any(item["type"] == "task.assigned" for item in initial["items"])
    post_fork_delivery(client, runtime, helper, contact, artifact["version_id"])
    assert observe(client, base)["items"] == initial["items"]
    assert events(client, base + "/observation", OPERATOR, after=initial["cursor"]) == []


def test_cross_team_observation_and_credentials_in_text(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, _, members, tokens = setup_team(client)
        change(client, base, "all", 0)
        other = ok(client.post("/v1/teams", headers=auth(OPERATOR), json={
            "request_id": key(), "roles": [{"role_id": "lead", "name": "Other", "prompt": "Plan"}],
            "observe_collaboration": True,
        }))
        other_base = "/v1/teams/" + other["team_id"]
        clean = observe(client, other_base)
        initial = observe(client, base)
        text = "请查看环境。COURSE_API_KEY=example-test-key，Authorization: Bearer test-only-secret"
        a, b = [m["member_id"] for m in members[:2]]
        result = send(client, base, tokens[a], request_id=key(), recipient_id=b, text=text)
        page = observe(client, base)
        assert "请查看环境" in page["items"][0]["text"]
        replay = events(client, base + "/observation", OPERATOR, after=initial["cursor"])
        for secret in ("example-test-key", "test-only-secret"):
            assert secret not in json.dumps(page) and secret not in json.dumps(replay)
        original = ok(client.get(base + "/messages/" + result["message_id"], headers=auth(tokens[b])))
        assert original["text"] == text
        assert not observe(client, other_base)["items"]
        foreign = events(client, base + "/observation", OPERATOR, after=clean["cursor"])
        assert [kind for kind, *_ in foreign] == ["stream.reset"]


def test_unlabelled_platform_credentials_and_unsafe_messages_are_masked_on_both_paths(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, _, members, tokens = setup_team(client)
        change(client, base, "all", 0)
        initial = observe(client, base)
        a, b = [m["member_id"] for m in members[:2]]
        secrets = (tokens[b], OPERATOR, "unlabelled-test-secret-in-a-key", "private-in-url", "test-only-long-secret")
        originals = [
            f"交接：{tokens[b]}，完成后通知我。 {OPERATOR}",
            "-----BEGIN PRIVATE KEY-----\nunlabelled-test-secret-in-a-key\n-----END PRIVATE KEY-----",
            "https://name:private-in-url@example.test/path",
            '{"client_secret": "test-only-long-secret"}',
        ]
        for text in originals:
            sent = send(client, base, tokens[a], request_id=key(), recipient_id=b, text=text)
            assert ok(client.get(base + "/messages/" + sent["message_id"], headers=auth(tokens[b])))["text"] == text
        # Previously issued credentials must stay hidden after rotation too.
        ok(client.post(f"{base}/members/{b}/credential", headers=auth(OPERATOR)))
        page = observe(client, base)
        stream = events(client, base + "/observation", OPERATOR, after=initial["cursor"])
        assert page["items"] == [item for _, data, _ in stream for item in data["items"]]
        assert len(page["items"]) == len(originals)
        assert all(secret not in json.dumps(page) for secret in secrets)
        assert "完成后通知我" in page["items"][0]["text"]


def test_exact_custom_credentials_are_hidden_even_with_punctuation_and_no_delimiters(tmp_path):
    operator, host = "test!@o.p+er#a$tor%", "private^host?testing!"
    with TestClient(app(tmp_path)) as client:
        base, _, members, tokens = setup_team(client)
        change(client, base, "all", 0)
    application = create_app(model=Model(), sandbox=Sandbox(), state_dir=tmp_path, bootstrap=bootstrap,
                             operator_token=operator, host_token=host, schedule=False)
    with TestClient(application) as client:
        before = ok(client.get(base + "/observation", headers=auth(operator)))
        a, b = [m["member_id"] for m in members[:2]]
        body = f"检查x{operator}y还有({host})和{operator}结束"
        send(client, base, tokens[a], request_id=key(), recipient_id=b, text=body)
        history = ok(client.get(base + "/observation", headers=auth(operator)))
        replay = events(client, base + "/observation", operator, after=before["cursor"])
        assert history["items"] == [m for _, data, _ in replay for m in data["items"]]
        assert history["items"][0]["text"] == "检查x[凭据已隐藏]y还有([凭据已隐藏])和[凭据已隐藏]结束"
        assert all(token not in json.dumps(history) for token in (operator, host))


def test_group_assignment_can_be_linked_when_registration_follows_the_conversation(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, members, tokens = setup_team(client)
        lid, a = lead["member_id"], members[0]["member_id"]
        earlier = send(client, base, OPERATOR, request_id=key(), kind="assignment", text="earlier")
        change(client, base, "future", 0)
        send(client, base, tokens[lid], request_id=key(), recipient_id=a, text="old scope",
             reply_to=earlier["message_id"])
        source = send(client, base, OPERATOR, request_id=key(), kind="assignment", text="public")
        send(client, base, tokens[lid], request_id=key(), recipient_id=a, text="check",
             reply_to=source["message_id"])
        old, pending = observe(client, base)["items"]
        assert not old.get("assignment_id") and earlier["message_id"] not in json.dumps(old)
        assert pending.get("assignment_id") == source["message_id"] and pending["goal_id"] is None
        goal = ok(client.post(base + "/goals", headers=auth(tokens[lid]),
                              json={"request_id": key(), "source_message_id": source["message_id"]}))
        assert observe(client, base)["items"][-1]["goal_id"] == goal["goal_id"]


def test_observation_follows_explicit_goal_and_task_notification_threads(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        lid, a, b = [m["member_id"] for m in (lead, *others[:2])]
        task = register(client, base, lid, tokens, goal, terms(a, b))
        notice = next(m for m in snapshot(client, base, tokens[a])["messages"] if m["text"] == "任务已登记")
        change(client, base, "all", 0)
        initial = observe(client, base)
        root = send(client, base, tokens[a], request_id=key(), recipient_id=lid, text="correction",
                    kind="correction", reply_to=notice["id"])
        send(client, base, tokens[lid], request_id=key(), recipient_id=a, text="ack", reply_to=root["message_id"])
        other = send(client, base, tokens[a], request_id=key(), recipient_id=b, goal_id=goal, text="goal only")
        send(client, base, tokens[b], request_id=key(), recipient_id=a, text="reply", reply_to=other["message_id"])
        send(client, base, tokens[b], request_id=key(), recipient_id=a, text="unrelated")
        items = observe(client, base, limit=5)["items"]
        assert [m["goal_id"] for m in items] == [goal, goal, goal, goal, None]
        assert [m.get("task_id") for m in items] == [task, task, None, None, None]
        assert not items[0]["reply_to"] and items[1]["reply_to"] == root["message_id"]
        assert notice["id"] not in json.dumps(items)
        stream = events(client, base + "/observation", OPERATOR, after=initial["cursor"])
        assert [item for _, data, _ in stream for item in data["items"]] == items


@pytest.mark.parametrize("operation,event", [("reject", "proposal.rejected"), ("withdraw", "proposal.withdrawn")])
def test_assistant_drafts_are_hidden_but_formal_decisions_remain_visible(tmp_path, operation, event):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        lid, a, b = [m["member_id"] for m in (lead, *others[:2])]
        scope, helper = key(), key()
        client.portal.call(partial(client.app.state.workspace.register_assistant, parent_session_id=lead["session_id"],
                                   session_id=helper, scope_id=scope, prompt="private prompt",
                                   version_ids=[], allowed_tools=["create_proposal"]))
        payload = {"request_id": key(), "goal_id": goal, "scope_id": scope, "terms": terms(a, b)}
        result = client.portal.call(client.app.state.collaboration.execute_tool, helper,
                                    "create_proposal", json.dumps(payload))
        assert result["ok"]
        proposal = result["result"]["proposal_id"]
        change(client, base, "all", 0)
        assert not observe(client, base)["items"]
        ok(action(client, proposal, tokens[a], "confirm"))
        actor = b if operation == "reject" else lid
        ok(action(client, proposal, tokens[actor], operation, reason="private reason"))
        items = observe(client, base)["items"]
        assert [(m["type"], m["actor_id"]) for m in items] == [("proposal.confirmed", a), (event, actor)]
        assert helper not in json.dumps(items) and "private" not in json.dumps(items)


def test_legacy_event_schema_and_counterproposal_projection(tmp_path):
    db = sqlite3.connect(tmp_path / "runtime.sqlite3")
    db.execute("CREATE TABLE delegation_events(seq INTEGER PRIMARY KEY, data TEXT NOT NULL)")
    db.close()
    with TestClient(app(tmp_path)) as client:
        base, lead, others, tokens, goal = context(client)
        a, b = [m["member_id"] for m in others[:2]]
        proposal = create(client, base, tokens[lead["member_id"]], goal, terms(a, b))["proposal_id"]
        ok(action(client, proposal, tokens[b], "counter", terms=terms(a, b, deliverables=["private change"])))
        ok(action(client, proposal, tokens[a], "reject", 2, reason="private assessment"))
        change(client, base, "all", 0)
        items = observe(client, base)["items"]
        assert [item["type"] for item in items] == ["proposal.created", "proposal.countered", "proposal.rejected"]
        assert items[1]["actor_id"] == b and items[2]["actor_id"] == a
        assert all(item["created_at"] for item in items)
        assert "private" not in json.dumps(items)
    # Upgrade an old table containing real historical rows, not just an empty schema.
    with sqlite3.connect(tmp_path / "runtime.sqlite3") as legacy:
        legacy.execute("ALTER TABLE delegation_events DROP COLUMN occurred_at")
    with TestClient(app(tmp_path)) as client:
        migrated = observe(client, base)["items"]
        assert [m["type"] for m in migrated] == [m["type"] for m in items]
        assert all(m["created_at"] for m in migrated)
