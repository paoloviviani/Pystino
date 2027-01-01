"""Ollama Cloud's hosted OpenAI-compatible API.

The cloud endpoint is https://ollama.com/v1 and uses an Ollama API key as a
bearer token. This is the hosted service, not a local Ollama server: there is no
local ``/api/show`` probe and no self-hosted zero-price behaviour here.
"""

from __future__ import annotations

from gateway.plugins.generic import GenericOpenAIPlugin


class OllamaPlugin(GenericOpenAIPlugin):
    """Ollama's online Pro/Max cloud serving API."""

    name = "ollama"
    label = "Ollama Cloud"
    description = (
        "Ollama's hosted cloud API for Pro and Max accounts. Uses an Ollama API key "
        "and the prices configured for each model."
    )
    default_base_url: str | None = "https://ollama.com/v1"
    requires_api_key = True
    # The cloud OpenAI-compatible chat endpoint does not expose logprobs, so the
    # generic yes/no judge cannot be used here.
    decisions = None
