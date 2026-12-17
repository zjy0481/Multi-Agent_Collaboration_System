"""The operator can build an editable roster without serialising prompts into Markdown."""

import pytest
from fastapi.testclient import TestClient

from test_collaboration import OPERATOR, app, auth, send, setup_team
from test_git_approvals import FileSandbox, GitModel, approvals, create_app_for_test, prepare_target
from test_scheduler import turns, wait_until
from test_teams import SAMPLES, sample


@pytest.mark.parametrize("directory,_lead", SAMPLES)
def test_preview_preserves_course_prompts_without_creating_a_team(tmp_path, directory, _lead):
    with TestClient(app(tmp_path), headers=auth(OPERATOR)) as client:
        markdown = sample(directory)
        preview = client.post("/v1/teams/preview", json={"roster": markdown})
        assert preview.status_code == 200, preview.text
        data = preview.json()
        assert data["name"] == markdown.splitlines()[0].removeprefix("# ").strip()
        assert len(data["roles"]) == 4
        assert all(r["prompt"] and r["prompt"] in markdown for r in data["roles"])
        assert client.get("/v1/teams").json() == []
        invalid = client.post("/v1/teams/preview", json={"roster": "not a roster"})
        assert invalid.status_code == 422 and invalid.json()["detail"]["line"] == 2


def test_create_from_roles_preserves_free_text_and_replays(tmp_path):
    prompt = "  协调以下工作\n```python\nprint('ok')\n```\n  "
    roles = [{"role_id": "lead", "name": "统筹 | 组长", "prompt": prompt},
             {"role_id": "writer", "name": "作者", "prompt": "写作"}]
    body = {"request_id": "manual", "name": "写作小组", "roles": roles}
    with TestClient(app(tmp_path), headers=auth(OPERATOR)) as client:
        response = client.post("/v1/teams", json=body)
        assert response.status_code == 201, response.text
        team = response.json()
        assert team["name"] == body["name"]
        assert team["members"][0]["prompt"] == prompt
        assert team["members"][0]["member_id"] == team["lead_member_id"]
        assert client.post("/v1/teams", json=body).json() == team
        assert client.post("/v1/teams", json={**body, "roles": roles[:1]}).status_code == 409
        for changes in ({"roles": []}, {"roles": [roles[0], roles[0]]},
                        {"roles": [{**roles[0], "prompt": "  "}]}, {"roles": [{**roles[0], "role_id": "1"}]},
                        {"roster": sample(SAMPLES[0][0])}):
            bad = client.post("/v1/teams", json={**body, "request_id": "invalid", **changes})
            assert bad.status_code == 422, bad.text
        assert len(client.get("/v1/teams").json()) == 1


def test_team_editor_is_operator_only(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, _, tokens = setup_team(client)
        member = auth(tokens[lead["member_id"]])
        for headers, status in [({}, 401), (member, 403)]:
            assert client.post("/v1/teams/preview", headers=headers,
                               json={"roster": sample(SAMPLES[0][0])}).status_code == status
            role = {"role_id": "writer", "name": "作者", "prompt": "写作"}
            assert client.post("/v1/teams", headers=headers,
                               json={"request_id": "a", "roles": [role]}).status_code == status
            assert client.post(base + "/members", headers=headers,
                               json={"request_id": "b", "expected_version": 1, **role}).status_code == status


def test_operator_activity_reports_new_members_and_work_without_session_data(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, _, tokens = setup_team(client)
        url = base + "/activity"
        assert client.get(url, headers=auth(tokens[lead["member_id"]])).status_code == 403
        result = client.get(url, headers=auth(OPERATOR))
        assert result.status_code == 200
        assert result.json()["version"] == 1
        assert all(member["status"] == "idle" for member in result.json()["members"])
        response = client.post(base + "/members", headers=auth(OPERATOR), json={
            "request_id": "add", "expected_version": 1, "role_id": "writer",
            "name": "作者", "prompt": "complete the report",
        })
        assert response.status_code == 201
        sent = send(client, base, OPERATOR, kind="assignment", request_id="task", text="plan")
        activity = client.get(url, headers=auth(OPERATOR)).json()
        assert activity["version"] == 2
        assert activity["members"][-1]["role_id"] == "writer"
        assert activity["assignments"][sent["message_id"]] == "pending"
        for member in activity["members"]:
            assert set(member) == {"id", "name", "role_id", "status"}
            assert member["status"] == ("queued" if member["id"] == lead["member_id"] else "idle")


def test_cancelled_assignment_is_not_reported_as_delivered(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, *_ = setup_team(client)
        mid = send(client, base, OPERATOR, request_id="task", kind="assignment", text="draft")["message_id"]
        terminated = client.post(f"{base}/assignments/{mid}/terminate", headers=auth(OPERATOR),
                                 json={"request_id": "stop", "reason": "cancel before registration"})
        assert terminated.status_code == 201
        activity = client.get(base + "/activity", headers=auth(OPERATOR)).json()
        assert activity["assignments"][mid] == "cancelled"


def test_assignment_and_member_show_pending_approval(tmp_path):
    prepare_target(tmp_path)
    with TestClient(create_app_for_test(tmp_path, GitModel(), FileSandbox())) as client:
        base, lead, _, tokens = setup_team(client)
        mid = send(client, base, OPERATOR, request_id="task", kind="assignment", text="commit")["message_id"]
        wait_until(lambda: approvals(client, base))
        wait_until(lambda: any(t["status"] == "waiting_approval"
                               for t in turns(client, lead["session_id"], tokens[lead["member_id"]])))
        activity = client.get(base + "/activity", headers=auth(OPERATOR)).json()
        assert activity["assignments"][mid] == "waiting_approval"
        member = next(m for m in activity["members"] if m["id"] == lead["member_id"])
        assert member["status"] == "waiting_approval"
