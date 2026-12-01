"""Model-facing collaboration argument feedback supports safe retries."""

import json

from fastapi.testclient import TestClient

from test_collaboration import OPERATOR, app, send, setup_team


def test_collaboration_tool_validation_feedback_is_actionable_and_value_free(tmp_path):
    with TestClient(app(tmp_path)) as client:
        base, lead, others, _ = setup_team(client)
        service = client.app.state.collaboration

        def execute(name, arguments):
            return client.portal.call(service.execute_tool, lead["session_id"], name, arguments)

        missing = execute("ask_human", json.dumps({"request_id": "q", "text": "Which rule?"}))
        assert missing == {"ok": False, "error": "Invalid collaboration tool arguments", "status": 422,
                           "errors": [{"path": ["source_message_id"], "code": "missing"}]}
        secret = "secret-in-unknown-field"
        invalid = execute("send_message", json.dumps({"request_id": "m", secret: secret}))
        assert {"path": ["text"], "code": "missing"} in invalid["errors"]
        assert {"path": ["<unknown>"], "code": "extra_forbidden"} in invalid["errors"]
        assert secret not in json.dumps(invalid)
        malformed = execute("send_message", '{"text": "secret-in-malformed-json"')
        assert malformed["status"] == 422
        assert "secret-in-malformed-json" not in json.dumps(malformed)

        work = send(client, base, OPERATOR, request_id="work", text="Investigate",
                    mentions=[lead["member_id"]])
        repaired = execute("ask_human", json.dumps({"request_id": "q", "text": "Which rule?",
                                                    "source_message_id": work["message_id"]}))
        assert repaired["ok"] is True
        assert repaired["result"]["question"]["source_message_id"] == work["message_id"]
