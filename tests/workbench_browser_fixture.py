"""Serve a fresh local database with deterministic team setup, no network model or Docker."""

import json
from pathlib import Path
import socket
import sys
from tempfile import mkdtemp

import uvicorn
from pytest import MonkeyPatch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collaboration_runtime.api import create_app
from collaboration_runtime.model import model_request_context
from collaboration_runtime.teams import LeadDecision
from offline_runtime import isolate_configuration
from test_collaboration import OPERATOR
from test_harness_pipeline import Pipeline
from test_scheduler import current_delivery
from test_workspace import MemorySandbox


async def first_member(roles):
    return LeadDecision(roles[0].role_id, "负责协调与交付")


class BrowserModel:
    """Exercise real delivery, tool use and clarification resume without a remote model."""

    def __init__(self):
        self.pipeline = Pipeline()

    async def complete(self, messages, tools):
        if tools:
            p = current_delivery(messages)
            team = self.app.state.teams.get(p["delivery"]["team_id"])
            if team["name"] == "额度续跑联测" and p["message"].get("kind") == "assignment":
                # Each call crosses several budget increments at once. The second
                # request must only run after the operator presses Continue.
                model_request_context.get()["record_attempt"](
                    {"status": "success", "usage": {"total_tokens": 350}})
                if messages[-1]["role"] == "tool":
                    return {"role": "assistant", "content": "Waiting to deliver."}
                return {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "register", "type": "function", "function": {
                        "name": "register_goal", "arguments": json.dumps({
                            "request_id": "register", "source_message_id": p["message"]["id"]})}}]}
            if team["name"] == "四角色回放":
                flow = self.pipeline
                flow.lead = next(m for m in team['members'] if m['member_id'] == team['lead_member_id'])
                flow.owners = [m for m in team['members'] if m != flow.lead]
                flow.reviewers = [flow.owners[1], flow.lead, flow.lead]
                flow.files = ["app.txt", "check.txt", "release.txt"]
                return await flow.complete(messages, tools)
        else:
            return {"role": "assistant", "content": "交付已记录"}
        last = messages[-1]
        done = {"role": "assistant", "content": "Done"}
        if last["role"] != "user":
            return done
        payload = json.loads(last["content"])
        message = payload.get("message", {})
        source = message.get("id")

        def call(name, **body):
            return {"id": name + source, "type": "function", "function": {
                "name": name, "arguments": json.dumps({"request_id": name + source, **body}),
            }}

        if message.get("kind") == "assignment" and message["text"] == "整理摘要":
            calls = [call("register_goal", source_message_id=source),
                     call("ask_human", source_message_id=source, text="摘要需要多长？", private=True)]
        elif message.get("kind") == "assignment" and message["text"] == "先确认再登记":
            calls = [call("ask_human", source_message_id=source, text="是否输出表格？", private=True)]
        elif payload.get("delivery", {}).get("purpose") == "clarification.resume":
            calls = [call("send_message", recipient_id="local-operator",
                          text="已收到长度要求：" + payload["answers"][0]["text"])]
        else:
            return done
        return {"role": "assistant", "content": None, "tool_calls": calls}


if __name__ == "__main__":
    root = ROOT / ".tmp"
    root.mkdir(exist_ok=True)
    directory = Path(mkdtemp(prefix="browser-", dir=root))
    isolate_configuration(directory, MonkeyPatch())
    (directory / "llm.toml").write_text("[runtime]\nmax_goal_reported_tokens = 100\n", encoding="utf-8")
    model = BrowserModel()
    application = create_app(model=model, sandbox=MemorySandbox(), state_dir=directory,
                             bootstrap=first_member, operator_token=OPERATOR)
    model.app = application
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        print(sock.getsockname()[1], flush=True)
        uvicorn.Server(uvicorn.Config(application, log_level="error")).run(sockets=[sock])
