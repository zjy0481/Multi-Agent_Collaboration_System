"""Offline tests never inherit access to the operator's live HTTP services."""
import os
from uuid import uuid4

import httpx
import pytest

from offline_runtime import isolate_configuration


# Test modules also enforce their own per-test prerequisites with skipif.
LIVE_SWITCHES = {
    "test_course_integration.py": ("RUN_LIVE_COURSE_TESTS",),
    "test_evaluation_reports_live.py": ("RUN_LIVE_COURSE_TESTS",),
    "test_delegation_live.py": ("RUN_LIVE_DELEGATION_TESTS",),
    "test_forks_live.py": ("RUN_LIVE_FORK_TESTS",),
    "test_live_search.py": ("RUN_LIVE_SEARCH_TESTS", "RUN_LIVE_COURSE_SEARCH_TESTS"),
}


@pytest.fixture(autouse=True)
def offline_http(request, monkeypatch, tmp_path_factory):
    """Reject network transports while keeping MockTransport and ASGI clients usable."""
    if any(os.getenv(flag) == "1" for flag in LIVE_SWITCHES.get(request.path.name, ())):
        return

    isolate_configuration(tmp_path_factory.getbasetemp() / uuid4().hex, monkeypatch)

    def reject(self, request):
        raise AssertionError("Offline test attempted HTTP. Inject a mock transport or an in-process client.")

    async def reject_async(self, request):
        reject(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reject)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject_async)


@pytest.fixture
def docker_team(tmp_path, request, monkeypatch):
    """Track volumes before preparation so partial team creation is also cleaned up."""
    from collaboration_runtime.sandbox import DockerSandbox

    sandbox = DockerSandbox(tmp_path / "sandbox", browser_image=getattr(request, "param", None))
    workspaces = set()
    prepare = sandbox.prepare

    def prepare_member(workspace_id):
        workspaces.add(workspace_id)
        return prepare(workspace_id)

    monkeypatch.setattr(sandbox, "prepare", prepare_member)
    try:
        yield sandbox
    finally:
        if workspaces:
            sandbox.cleanup(*workspaces)
