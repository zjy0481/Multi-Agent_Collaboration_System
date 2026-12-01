import json

import pytest
from fastapi.testclient import TestClient

from test_collaboration import app
from test_delegation import context
from test_goal_lifecycle import key, lifecycle


@pytest.mark.parametrize("extra", [
    {},
    {"reason": "private reason"},
    {"evidence": ["private evidence"]},
])
def test_failed_goal_tool_explains_missing_reason_or_evidence_without_mutation(tmp_path, extra):
    with TestClient(app(tmp_path)) as client:
        base, lead, _, tokens, goal_id = context(client)
        token = tokens[lead["member_id"]]
        before = lifecycle(client, base, token, goal_id)
        args = {"goal_id": goal_id, "request_id": key(), "expected_revision": 1,
                "outcome": "failed", **extra}
        result = client.portal.call(client.app.state.collaboration.execute_tool,
                                    lead["session_id"], "close_goal", json.dumps(args))

        assert result["ok"] is False and result["status"] == 422
        assert result["errors"] == [{"path": [], "code": "failed_goal_evidence_required"}]
        assert "reason" in result["error"] and "at least one evidence" in result["error"]
        assert "private reason" not in str(result) and "private evidence" not in str(result)
        assert lifecycle(client, base, token, goal_id) == before
