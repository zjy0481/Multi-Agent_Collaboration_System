"""Serve a fresh local database with deterministic team setup, no network model or Docker."""

import json
from pathlib import Path
import socket
import sys
from tempfile import mkdtemp

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from collaboration_runtime.api import create_app
from collaboration_runtime.teams import LeadDecision
from test_collaboration import OPERATOR, Sandbox


async def first_member(roles):
    return LeadDecision(roles[0].role_id, "负责协调与交付")


class BrowserModel:
    """Exercise real delivery, tool use and clarification resume without a remote model."""

    async def complete(self, messages, tools):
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
    application = create_app(model=BrowserModel(), sandbox=Sandbox(), state_dir=directory,
                             bootstrap=first_member, operator_token=OPERATOR)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        print(sock.getsockname()[1], flush=True)
        uvicorn.Server(uvicorn.Config(application, log_level="error")).run(sockets=[sock])
