"""Ollama Cloud's hosted OpenAI-compatible provider."""

from __future__ import annotations

from typing import Any

import httpx
from gateway.catalogue import load_catalogue
from gateway.config import UpstreamSettings
from gateway.plugins import registry
from gateway.plugins.ollama import OllamaPlugin
from gateway.upstream import OpenAICompatibleUpstream


class TestOllamaCloud:
    def test_the_preset_uses_the_official_hosted_endpoint(self) -> None:
        entry = load_catalogue(override_dir=None).entries["ollama"]
        assert entry.plugin == "ollama"
        assert entry.base_url == "https://ollama.com/v1"
        assert entry.effective_base_url == "https://ollama.com/v1"

        described = {row["name"]: row for row in registry.describe()}["ollama"]
        assert described["protocol"] == "openai"
        assert described["default_base_url"] == "https://ollama.com/v1"
        assert described["requires_api_key"] is True
        assert described["self_hosted"] is False
        assert described["supports_decisions"] is False

    async def test_models_and_chat_use_the_hosted_api_with_bearer_auth(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/v1/models":
                return httpx.Response(
                    200,
                    json={"object": "list", "data": [{"id": "gemma4:31b", "object": "model"}]},
                )
            if request.url.path == "/v1/chat/completions":
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"role": "assistant", "content": "Hello"}}]},
                )
            raise AssertionError(f"unexpected request: {request.method} {request.url}")

        entry = load_catalogue(override_dir=None).entries["ollama"]
        base_url = entry.effective_base_url
        assert base_url is not None
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        upstream = OpenAICompatibleUpstream(
            UpstreamSettings(base_url=base_url, api_key="test-key"),
            client,
            plugin=OllamaPlugin(),
        )

        models = await upstream.list_models()
        completion = await upstream.chat_completion(
            {"model": "gemma4:31b", "messages": [{"role": "user", "content": "Hi"}]}
        )

        assert models.status_code == 200
        assert models.payload is not None
        assert models.payload["data"][0]["id"] == "gemma4:31b"
        assert completion.status_code == 200
        assert [request.url.path for request in requests] == [
            "/v1/models",
            "/v1/chat/completions",
        ]
        assert all(request.url.scheme == "https" for request in requests)
        assert all(request.url.host == "ollama.com" for request in requests)
        assert {request.headers["authorization"] for request in requests} == {"Bearer test-key"}
        assert not any(request.url.path == "/api/show" for request in requests)

    def test_the_plugin_does_not_inherit_self_hosted_behaviour(self) -> None:
        plugin: Any = OllamaPlugin()
        assert not getattr(plugin, "self_hosted", False)
        assert plugin.decisions is None
