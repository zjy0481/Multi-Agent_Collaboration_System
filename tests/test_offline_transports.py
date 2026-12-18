"""The offline suite never reaches a real provider through HTTPX."""
import asyncio

import httpx
import pytest


def test_offline_network_transport_guard_does_not_block_mocks():
    # A synthetic URL has no network endpoint. The policy must reject the
    # default transport before the protocol handler or DNS is reached.
    request = httpx.Request("POST", "offline://synthetic/model")
    with httpx.HTTPTransport() as transport, pytest.raises(AssertionError, match="Offline test"):
        transport.handle_request(request)

    async def check():
        async with httpx.AsyncHTTPTransport() as network:
            with pytest.raises(AssertionError, match="Offline test"):
                await network.handle_async_request(request)
        stub = httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True}))
        async with httpx.AsyncClient(transport=stub) as client:
            assert (await client.post("https://model.example.invalid/fixture")).json() == {"ok": True}

    asyncio.run(check())


def test_offline_runtime_defaults_are_isolated(tmp_path_factory):
    import os
    from pathlib import Path
    from collaboration_runtime import model, search

    base = tmp_path_factory.getbasetemp()
    # Check the paths first, without opening an operator file on failure.
    assert model.PROJECT_ENV.is_relative_to(base)
    assert search.PROJECT_ENV == model.PROJECT_ENV
    assert Path(os.environ["COLLABORATION_STATE_DIR"]).is_relative_to(base)
    controlled = ("COURSE_API_KEY", "OPENCODE_API_KEY", "DEEPSEEK_API_KEY", "EXA_API_KEY",
                  "COURSE_SEARCH_API_KEY", "COLLABORATION_GITHUB_TARGET", "COLLABORATION_GIT_TARGETS_DIR")
    assert all(key not in os.environ for key in controlled)
    assert model.read_llm_config() == {}
    assert search.SearchClient.from_env() is None
