"""Exercise real checkpoints without talking to Docker or to a provider."""
import json
import subprocess

import pytest
from fastapi.testclient import TestClient

from collaboration_runtime.sandbox import DockerSandbox

from test_collaboration import OPERATOR, auth
from test_delegation import ok, terms
from test_delivery_priority import scheduler
from test_harness_recovery import build, run_until_idle, service, workflow
from test_scheduler import Sandbox, current_delivery, tool
from test_task_results import register, submission, submit


class OfflineDocker(Sandbox):
    problem = "docker"
    checks = 0

    def probe_environment(self, *, browser=False):
        self.checks += 1
        return self.problem


class Work:
    def __init__(self):
        self.checked = set()
        self.independent = None
        self.seen = []

    async def complete(self, messages, tools):
        p = current_delivery(messages)
        if p["delivery"]["purpose"] == "task.assigned":
            task = p["task"]["id"]
            self.seen.append(task)
            if task != self.independent and task not in self.checked:
                self.checked.add(task)
                return tool("run_command", task, {"command": "check-" + task})
        return {"role": "assistant", "content": "Noted"}


def recheck(client, queue, *, expired=False):
    def due():
        with queue.db:
            queue.db.execute("UPDATE work_recovery SET next_at=0 WHERE state='waiting_environment'")
            if expired:
                queue.db.execute("UPDATE environment_waits SET deadline=0")
    client.portal.call(due)
    client.portal.call(queue.runtime.environment.recheck_due)
    run_until_idle(client, queue)


def activity(client, base):
    return ok(client.get(base + "/activity", headers=auth(OPERATOR)))


def test_environment_is_confirmed_coalesced_and_resumes_after_restart(tmp_path):
    model, sandbox = Work(), OfflineDocker()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, first, version = build(client)
        second = register(client, base, lead["member_id"], tokens, goal,
                          terms(reviewer["member_id"], lead["member_id"]))
        model.independent = register(client, base, lead["member_id"], tokens, goal,
                                     terms(lead["member_id"], owner["member_id"]))
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert model.independent in model.seen
        assert not sandbox.commands
        assert not activity(client, base).get("environment_requests")
        recheck(client, queue)
        recheck(client, queue)
        request, = activity(client, base)["environment_requests"]
        assert request["dependency"] == "docker" and request["affected"] == 2
        assert "Docker" in request["action"] and "自动" in request["condition"]
        assert request["next_check_at"] and not sandbox.commands
        entry, = workflow(client, base).values()
        assert entry["status"] == "waiting_environment"
        assert client.portal.call(lambda: queue.db.execute("SELECT count(*) FROM human_questions").fetchone()[0]) == 0
    with TestClient(service(tmp_path, model, sandbox)) as client:
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert not sandbox.commands
        sandbox.problem = None
        recheck(client, queue)
        recheck(client, queue)
        assert sorted(cmd for _, cmd in sandbox.commands) == sorted(["check-" + first, "check-" + second])
        assert not activity(client, base).get("environment_requests")
        assert client.portal.call(lambda: queue.db.execute("SELECT count(*) FROM events WHERE type='environment.requested'").fetchone()[0]) == 1


@pytest.mark.parametrize("ending", ["submitted", "expired", "cancelled"])
def test_expired_or_outdated_tool_is_never_started(tmp_path, ending):
    model, sandbox = Work(), OfflineDocker()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, lead, owner, reviewer, tokens, goal, task, version = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert not sandbox.commands
        recheck(client, queue)
        if ending == "submitted":
            ok(submit(client, f"{base}/tasks/{task}", tokens[owner["member_id"]], submission(version)))
        elif ending == "cancelled":
            from test_goal_lifecycle import terminate
            ok(terminate(client, base, OPERATOR, goal, 1, "cancelled"))
        sandbox.problem = None
        recheck(client, queue, expired=ending == "expired")
        assert not sandbox.commands
        assert not activity(client, base).get("environment_requests")
        if ending == "expired":
            assert "失败" in json.dumps(workflow(client, base), ensure_ascii=False)


def test_single_short_outage_does_not_require_operator(tmp_path):
    model, sandbox = Work(), OfflineDocker()
    with TestClient(service(tmp_path, model, sandbox)) as client:
        base, *rest = build(client)
        queue = scheduler(client)
        run_until_idle(client, queue)
        assert not sandbox.commands
        sandbox.problem = None
        recheck(client, queue)
        assert len(sandbox.commands) == 1
        assert not activity(client, base).get("environment_requests")
        assert not client.portal.call(lambda: queue.db.execute(
            "SELECT 1 FROM events WHERE type='environment.requested'").fetchone())


def test_docker_validation_passes_requested_mode_to_isolated_runner(tmp_path, monkeypatch):
    sandbox = DockerSandbox(tmp_path)
    inputs = []
    monkeypatch.setattr(sandbox, "_validation_image_id", lambda image: "sha256:" + "a" * 64)
    monkeypatch.setattr(sandbox, "_remove_validation_volume", lambda name: True)

    def capture(*args, **kwargs):
        inputs.append(json.loads(kwargs["stdin_data"]))
        return {"exit_code": 125, "timed_out": False}
    monkeypatch.setattr(sandbox, "_execute", capture)
    for mode in ("test", "probe"):
        sandbox.run_validation("developer", inputs={}, manifest=[], command="true", mode=mode,
                               assertion_ids=["works"] if mode == "test" else [], expected_exit_codes=[0])
    assert [request.get("mode") for request in inputs] == ["test", "probe"]


@pytest.mark.parametrize(("browser", "condition", "expected"), [
    (False, "ready", None),
    (True, "unconfigured", None),
    (True, "missing", "browser_image"),
    (False, "missing", "sandbox_image"),
    (False, "unavailable", "docker"),
    (False, "timeout", "docker"),
    (False, "absent", "docker_cli"),
])
def test_host_probe_never_starts_a_container_or_pulls_an_image(tmp_path, monkeypatch, browser, condition, expected):
    image = None if condition == "unconfigured" else "browser:local"
    sandbox = DockerSandbox(tmp_path, image="worker:local", browser_image=image)
    calls = []

    def inspect(command, **kwargs):
        assert command[0] == "docker" and kwargs["timeout"] <= 5
        calls.append(command[1])
        if condition == "absent":
            raise FileNotFoundError()
        if condition == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if command[1] == "image":
            assert command[2] == "inspect"
            assert command[-1] == (image if browser else "worker:local")
            ok = condition == "ready"
            return subprocess.CompletedProcess(command, int(not ok), "sha256:" + "a" * 64 if ok else "")
        assert command[1] == "info"
        return subprocess.CompletedProcess(command, int(condition == "unavailable"), b"27.0.0")

    monkeypatch.setattr(subprocess, "run", inspect)
    assert sandbox.probe_environment(browser=browser) == expected
    if condition == "unconfigured":
        assert not calls
    else:
        assert calls == (["image"] if condition == "ready" else ["image", "info"])
