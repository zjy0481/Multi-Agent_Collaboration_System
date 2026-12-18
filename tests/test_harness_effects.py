"""Recovery changes model call IDs without repeating acknowledged business effects."""

import json

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.context_window import bounded_messages, size
from collaboration_runtime.model import ModelUnavailable
from test_delivery_priority import scheduler
from test_harness_recovery import build, due, run_until_idle, service
from test_scheduler import Sandbox, current_delivery, tool


class Files(Sandbox):
    data = b"first draft"

    def read_bytes(self, workspace_id, path):
        assert path == "draft.txt"
        return self.data


class RepeatedEffects:
    count = 0

    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        if payload["delivery"]["purpose"] != "task.assigned":
            return {"role": "assistant", "content": "Noted"}
        self.count += 1
        if self.count in (1, 4):
            return tool("publish_artifact", f"publish-{self.count}", {
                "path": "draft.txt", "reader_session_ids": self.readers,
            })
        if self.count in (2, 5):
            return tool("send_message", f"progress-{self.count}", {
                "request_id": f"req-{self.count}", "kind": "progress", "text": "Ready for a first look",
            })
        if self.count == 3:
            raise ModelUnavailable("model decision timed out")
        return {"role": "assistant", "content": "Noted"}


@pytest.mark.parametrize("change", ["none", "content", "readers"])
def test_recovery_deduplicates_effects_but_rechecks_content_and_audience(tmp_path, change):
    model, files = RepeatedEffects(), Files()
    with TestClient(service(tmp_path, model, files)) as client:
        base, lead, owner, reviewer, tokens, goal, task, _ = build(client)
        model.readers = [reviewer["session_id"]]
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.count == 3
        if change == "content":
            files.data = b"updated draft"
        elif change == "readers":
            model.readers.append(lead["session_id"])
        due(client, queue)
        run_until_idle(client, queue)
        assert model.count == 6

        def audit():
            return (
                queue.db.execute("SELECT count(*) FROM artifact_versions WHERE source_path='draft.txt'").fetchone()[0],
                queue.db.execute("SELECT count(*) FROM team_messages WHERE text='Ready for a first look'").fetchone()[0],
                [json.loads(row[0]) for row in queue.db.execute(
                    "SELECT result FROM execution_receipts WHERE name='publish_artifact' ORDER BY step")],
            )
        publications, sent, receipts = client.portal.call(audit)
        assert publications == (1 if change == "none" else 2)
        assert sent == 1
        assert len(receipts) == 2 and all(r["ok"] for r in receipts)
        assert len({r["result"]["version_id"] for r in receipts}) == publications


def test_compaction_keeps_exact_test_receipt_even_after_a_large_log():
    current = [
        {"role": "user", "content": json.dumps({"delivery": {"purpose": "task.ready"}})},
        tool("run_validation", "test", {"command": "python3 check.py"}),
        {"role": "tool", "tool_call_id": "test", "content": json.dumps({"ok": True, "result": {
            "stdout": "x" * 40000, "stderr": "", "passed": False, "exit_code": 0, "timed_out": False,
            "assertions": {"status": "failed", "assertions": [{"id": "conflict", "passed": False}]},
            "verification_receipt_id": "turn:17:0", "command_sha256": "d" * 64,
            "inputs": [{"version_id": "app-v3", "sha256": "a" * 64, "path": "server.py"}],
        }})},
    ]
    messages = bounded_messages({"role": "system", "content": "System"}, [], current, 4200, None)
    assert size(messages) <= 4200
    record = json.loads(messages[-1]["content"]).get("result", {})
    assert record.get("verification_receipt_id") == "turn:17:0"
    assert record["passed"] is False and record["exit_code"] == 0
    assert record["inputs"][0]["version_id"] == "app-v3" and record["assertions"]["status"] == "failed"
    assert "conflict" in messages[-1]["content"] and len(current[-1]["content"]) > 40000

class EquivalentEffects(RepeatedEffects):
    async def complete(self, messages, tools):
        payload = current_delivery(messages)
        if payload["delivery"]["purpose"] != "task.assigned":
            return {"role": "assistant", "content": "Noted"}
        self.count += 1
        if self.count in (1, 4):
            args = {"path": "draft.txt", "reader_session_ids": self.readers if self.count == 1 else list(reversed(self.readers))}
            if self.count == 4:
                args.update(artifact_id=None, force_new_version=getattr(self, "force_new", False), share_with_operator=False)
            return tool("publish_artifact", f"publish-{self.count}", args)
        if self.count in (2, 5):
            args = {"request_id": f"req-{self.count}", "kind": "progress", "text": "Ready for a first look",
                    "mentions": self.mentions if self.count == 2 else list(reversed(self.mentions))}
            if self.count == 5:
                args.update(recipient_id=None, reply_to=None, goal_id=None)
            return tool("send_message", f"progress-{self.count}", args)
        if self.count == 3:
            raise ModelUnavailable("model decision timed out")
        return {"role": "assistant", "content": "Noted"}


@pytest.mark.parametrize("aliases", [False, True])
def test_recovery_normalizes_equivalent_effect_arguments(tmp_path, aliases):
    model, files = EquivalentEffects(), Files()
    with TestClient(service(tmp_path, model, files)) as client:
        base, lead, owner, reviewer, tokens, goal, task, _ = build(client)
        model.readers = [lead["session_id"], reviewer["session_id"]]
        model.mentions = [lead["member_id"], reviewer["member_id"]]
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.count == 3
        if aliases:
            model.readers = [owner["member_id"], lead["member_id"], reviewer["session_id"]]
        due(client, queue)
        run_until_idle(client, queue)
        assert model.count == 6

        def audit():
            return (
                queue.db.execute("SELECT count(*) FROM artifact_versions WHERE source_path='draft.txt'").fetchone()[0],
                queue.db.execute("SELECT count(*) FROM team_messages WHERE text='Ready for a first look'").fetchone()[0],
                [json.loads(row[0]) for row in queue.db.execute(
                    "SELECT result FROM execution_receipts WHERE name IN ('publish_artifact','send_message') ORDER BY step")],
            )
        publications, sent, receipts = client.portal.call(audit)
        assert (publications, sent) == (1, 1)
        assert len(receipts) == 4 and all(receipt["ok"] for receipt in receipts)


def test_recovery_respects_force_new_version(tmp_path):
    model, files = EquivalentEffects(), Files()
    model.force_new = True
    with TestClient(service(tmp_path, model, files)) as client:
        base, lead, owner, reviewer, tokens, goal, task, _ = build(client)
        model.readers = [lead["session_id"], reviewer["session_id"]]
        model.mentions = [lead["member_id"], reviewer["member_id"]]
        queue = scheduler(client)
        run_until_idle(client, queue)
        due(client, queue)
        run_until_idle(client, queue)
        def audit():
            return queue.db.execute("SELECT count(*) FROM artifact_versions WHERE source_path='draft.txt'").fetchone()[0]
        assert client.portal.call(audit) == 2
