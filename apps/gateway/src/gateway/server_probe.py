"""Probing a self-hosted OpenAI-compatible server (vLLM, SGLang, llama.cpp, Ollama).

What a self-hosted server can do depends on how it was started, and nothing in
``/v1/models`` says so: a vLLM started without ``--tool-call-parser`` accepts a
tool request and answers with the model's raw tool markup as plain text, and a
llama.cpp without ``--jinja`` cannot parse one at all. An administrator adding
such a model by hand has no way to know, and the chat then fails in ways that look
like the model's fault. This module asks the server, once, when its models are
listed, imported or refreshed in the console, and reports what it found.

Ollama is the exception to running inference: its ``POST /api/show`` reports
each model's capabilities (``completion``, ``vision``, ``tools``, ``thinking``,
``embedding``) and context length from the manifest without loading the model
into VRAM, so probing Ollama never sends ``/v1/chat/completions``.

**It proposes; it never decides.** The result is values the console shows and the
administrator confirms (``context_window``, ``supported_features``,
``input_modalities``) plus warnings. Nothing here writes to the database, so a
value an administrator set is never overwritten: the callers only offer a
proposal where the model has no value of its own.

**These requests are not metered.** They go through the control-plane HTTP client
straight to the administrator's own server, never through ``routers/_metered``,
so they create no usage record, reserve no quota and bill nobody. For servers
that need a live check, the tool request is one small non-streaming call
(``max_tokens`` 128) and the whole probe is at most one identity request and one
chat request per model, each time-bounded.

The parsing is separate from the HTTP so each server's response can be tested
from a recorded fixture.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)

VLLM: Final = "vllm"
SGLANG: Final = "sglang"
LLAMACPP: Final = "llamacpp"
OLLAMA: Final = "ollama"
FLAVOURS: Final = (VLLM, SGLANG, LLAMACPP, OLLAMA)

LABELS: Final = {
    VLLM: "vLLM",
    SGLANG: "SGLang",
    LLAMACPP: "llama.cpp",
    OLLAMA: "Ollama",
}

#: The most generation probes in one listing. A llama.cpp router or a vLLM behind
#: a proxy can list many; each probe is a (tiny) generation on the administrator's
#: own server, and nobody needs forty of them at once. Ollama's metadata-only
#: probes are not generation calls and are not capped here.
MAX_PROBED_MODELS: Final = 8
#: Generations in flight at once. A llama-server often has two slots.
CONCURRENCY: Final = 2
#: Metadata-only ``/api/show`` calls to Ollama in flight at once (no VRAM load).
OLLAMA_SHOW_CONCURRENCY: Final = 8
IDENTITY_TIMEOUT: Final = httpx.Timeout(5.0, connect=3.0)
#: A CPU server may need most of this to evaluate a tool-laden prompt once.
TOOL_TIMEOUT: Final = httpx.Timeout(60.0, connect=3.0)

#: What each server needs started with, to parse tool calls and reasoning.
TOOL_FLAGS: Final = {
    VLLM: "--enable-auto-tool-choice --tool-call-parser <parser>",
    SGLANG: "--tool-call-parser <parser>",
    LLAMACPP: "--jinja",
}
REASONING_FLAGS: Final = {
    VLLM: "--reasoning-parser <parser>",
    SGLANG: "--reasoning-parser <parser>",
    LLAMACPP: "--reasoning-format deepseek",
}

#: Tool-call markup a model emits when the server's parser did not take it out of
#: the text: ``(marker, {flavour: parser name})``. The parser names are the ones
#: each server documents for that model family; a flavour with no entry gets the
#: generic advice (the parser for the model).
_TOOL_MARKUP: Final[tuple[tuple[str, Mapping[str, str]], ...]] = (
    # DeepSeek's DSML markup uses FULLWIDTH VERTICAL LINE (U+FF5C).
    ("<\uff5cDSML\uff5c", {SGLANG: "deepseekv4"}),
    ("<tool_call>", {VLLM: "hermes", SGLANG: "qwen25"}),
    ("<|tool_call_begin|>", {VLLM: "kimi_k2", SGLANG: "kimi_k2"}),
    ("[TOOL_CALLS]", {VLLM: "mistral", SGLANG: "mistral"}),
    ("<|python_tag|>", {VLLM: "llama3_json", SGLANG: "llama3"}),
    ("<function=", {}),
)
_THINK_MARKUP: Final = ("<think>", "</think>")

#: The tool the probe offers. Its only job is to make a tool-capable model call it.
_PROBE_TOOL: Final = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "The city name."}},
            "required": ["city"],
        },
    },
}


@dataclass(frozen=True, slots=True)
class ServerIdentity:
    """What the server says it is. Every field is optional: a server that
    answers nothing is still usable, it is just not described."""

    flavour: str | None = None
    version: str | None = None
    #: llama.cpp: ``/props`` ``default_generation_settings.n_ctx``, which is the
    #: context of one slot (the configured context divided by ``-np``).
    context_window: int | None = None
    slots: int | None = None

    @property
    def label(self) -> str | None:
        if self.flavour is None:
            return None
        name = LABELS[self.flavour]
        return f"{name} {self.version}" if self.version else name


@dataclass(frozen=True, slots=True)
class ModelProbe:
    """What one model on the server turned out to support."""

    #: ``True``: the server returned proper ``tool_calls`` (or Ollama declared
    #: ``tools``). ``False``: tools are present but the server's parser is
    #: missing (markup in the answer, or the server refused the request for
    #: want of the flag). ``None``: unknown or not advertised.
    tools: bool | None = None
    #: ``True`` when the server separated reasoning from the answer or the model
    #: visibly reasons (or Ollama declared ``thinking``); ``None`` otherwise.
    reasoning: bool | None = None
    context_window: int | None = None
    warnings: tuple[str, ...] = ()
    #: Text by default for a text-only probe; Ollama's ``/api/show`` can also
    #: report ``("text", "image")`` when the model declares ``vision``.
    input_modalities: tuple[str, ...] = ("text",)

    @property
    def supported_features(self) -> tuple[str, ...]:
        features: list[str] = []
        if self.tools:
            features.append("tools")
        if self.reasoning:
            features.append("reasoning")
        return tuple(features)


@dataclass(frozen=True, slots=True)
class OllamaModelInfo:
    """Metadata read from Ollama's ``POST /api/show`` without loading the model."""

    context_window: int | None = None
    #: Lower-cased capabilities reported by Ollama >= 0.6.4, or ``None`` when
    #: absent (older Ollama).
    capabilities: frozenset[str] | None = None

    @property
    def is_embedding(self) -> bool:
        return (
            self.capabilities is not None
            and "embedding" in self.capabilities
            and "completion" not in self.capabilities
        )

    @property
    def tools(self) -> bool | None:
        if self.capabilities is None:
            return None
        return True if "tools" in self.capabilities else None

    @property
    def reasoning(self) -> bool | None:
        if self.capabilities is None:
            return None
        return True if "thinking" in self.capabilities else None

    @property
    def vision(self) -> bool | None:
        if self.capabilities is None:
            return None
        return "vision" in self.capabilities

    @property
    def input_modalities(self) -> tuple[str, ...]:
        if self.capabilities is None:
            return ()
        modalities = ["text"]
        if self.vision:
            modalities.append("image")
        if "audio" in self.capabilities:
            modalities.append("audio")
        return tuple(modalities)

    @property
    def unsupported_capabilities(self) -> tuple[str, ...]:
        """Capabilities this integration must not silently treat as chat."""
        if self.capabilities is None:
            return ()
        supported = {"completion", "embedding", "vision", "tools", "thinking"}
        return tuple(sorted(self.capabilities - supported))

    @property
    def has_unsupported_task(self) -> bool:
        """Whether the capabilities do not declare exactly one served task."""
        if self.capabilities is None:
            return False
        return ("completion" in self.capabilities) == ("embedding" in self.capabilities)


@dataclass(frozen=True, slots=True)
class ServerProbe:
    """The whole result: the server, warnings about the server, one probe per model."""

    server: str | None = None
    warnings: tuple[str, ...] = ()
    models: Mapping[str, ModelProbe] = field(default_factory=dict)


# -- parsing: pure, tested from fixtures ---------------------------------------


def root_url(base_url: str) -> str:
    """The server's root from its OpenAI base URL: ``http://h:8000/v1`` -> ``http://h:8000``.

    ``/props``, ``/version`` and ``/server_info`` are not under ``/v1``.
    """
    parts = urlsplit(base_url.strip())
    path = parts.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[: -len("/v1")]
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def parse_identity(flavour: str, body: Any) -> ServerIdentity | None:
    """Read one server's own identity endpoint, or ``None`` if it is not that.

    * vLLM ``GET /version``: ``{"version": "0.11.0"}``.
    * SGLang ``GET /server_info`` (``/get_server_info`` before it): the launch
      arguments flat, with ``version`` among them.
    * llama.cpp ``GET /props``: ``default_generation_settings.n_ctx``,
      ``total_slots`` and ``build_info`` (``"b6123-abcdef0"``).
    * Ollama ``GET /api/version``: ``{"version": "0.6.5"}``.
    """
    if not isinstance(body, dict):
        return None
    if flavour == VLLM:
        version = body.get("version")
        return ServerIdentity(VLLM, version) if isinstance(version, str) else None
    if flavour == SGLANG:
        # The launch arguments carry no marker of their own, so anything that
        # looks like SGLang's: a version string plus a server-args field.
        version = body.get("version")
        if not isinstance(version, str) and "model_path" not in body:
            return None
        return ServerIdentity(SGLANG, version if isinstance(version, str) else None)
    if flavour == LLAMACPP:
        settings = body.get("default_generation_settings")
        if not isinstance(settings, dict) and "total_slots" not in body:
            return None
        n_ctx = _positive_int(settings.get("n_ctx")) if isinstance(settings, dict) else None
        build = body.get("build_info")
        return ServerIdentity(
            LLAMACPP,
            build if isinstance(build, str) else None,
            context_window=n_ctx,
            slots=_positive_int(body.get("total_slots")),
        )
    if flavour == OLLAMA:
        version = body.get("version")
        return (
            ServerIdentity(OLLAMA, version)
            if isinstance(version, str) and version.strip()
            else None
        )
    return None


#: ``owned_by`` values in ``/v1/models`` that identify a server when its own
#: identity endpoint did not answer. Ollama library models report ``library``.
_OWNED_BY_FLAVOURS: Final[Mapping[str, str]] = {
    VLLM: VLLM,
    SGLANG: SGLANG,
    LLAMACPP: LLAMACPP,
    OLLAMA: OLLAMA,
    "library": OLLAMA,
}


def flavour_from_models(payload: Any) -> str | None:
    """Which server a ``/v1/models`` listing came from, by its ``owned_by``.

    The fallback when the identity endpoint answered nothing: vLLM says
    ``vllm``, SGLang ``sglang``, llama.cpp ``llamacpp``, and Ollama ``library``
    (or ``ollama``).
    """
    for entry in _model_entries(payload):
        owner = str(entry.get("owned_by") or "").lower().replace(".", "").replace("-", "")
        if owner in _OWNED_BY_FLAVOURS:
            return _OWNED_BY_FLAVOURS[owner]
    return None


_NUM_CTX_RE: Final = re.compile(r'(?m)^\s*num_ctx\s+"?(\d+)"?\s*$')


def parse_ollama_show(body: Any) -> OllamaModelInfo:
    """Extract context window and capabilities from Ollama's ``POST /api/show``.

    A Modelfile's ``num_ctx`` parameter overrides the architecture's context
    length at runtime, so it wins when set; otherwise ``<arch>.context_length``
    from ``model_info`` is read. ``capabilities`` is present on Ollama 0.6.4+.
    """
    if not isinstance(body, dict):
        return OllamaModelInfo()

    context_window: int | None = None
    parameters = body.get("parameters")
    if isinstance(parameters, str) and (match := _NUM_CTX_RE.search(parameters)):
        context_window = _positive_int(match.group(1))

    if context_window is None:
        model_info = body.get("model_info")
        if isinstance(model_info, dict):
            arch = model_info.get("general.architecture")
            if isinstance(arch, str) and arch.strip():
                context_window = _positive_int(model_info.get(f"{arch}.context_length"))
            if context_window is None:
                for key, value in model_info.items():
                    if (
                        isinstance(key, str)
                        and key.endswith(".context_length")
                        and key.count(".") == 1
                    ):
                        context_window = _positive_int(value)
                        if context_window is not None:
                            break

    capabilities: frozenset[str] | None = None
    raw_caps = body.get("capabilities")
    if isinstance(raw_caps, list):
        parsed_caps = frozenset(
            item.strip().lower() for item in raw_caps if isinstance(item, str) and item.strip()
        )
        if parsed_caps:
            capabilities = parsed_caps

    return OllamaModelInfo(context_window=context_window, capabilities=capabilities)


def _ollama_version_at_least(version: str | None, minimum: tuple[int, int, int]) -> bool | None:
    """Compare an Ollama version when it has the usual numeric shape."""
    if not version:
        return None
    match = re.match(r"^\s*(\d+)\.(\d+)(?:\.(\d+))?", version)
    if match is None:
        return None
    actual = tuple(int(part or 0) for part in match.groups())
    return actual >= minimum


def analyse_ollama_show(body: Any, *, server_version: str | None = None) -> ModelProbe:
    """Turn an Ollama ``/api/show`` body into a :class:`ModelProbe`.

    ``thinking`` was added to the capabilities list in Ollama 0.9.0. On an
    older server its absence means "not reported", not "not supported".
    """
    if not isinstance(body, dict):
        return ModelProbe(
            input_modalities=(),
            warnings=(
                "Ollama's /api/show returned no readable metadata; context window, "
                "modalities and capabilities are unknown.",
            ),
        )
    info = parse_ollama_show(body)
    if info.capabilities is None:
        return ModelProbe(
            context_window=info.context_window,
            input_modalities=("text",),
            warnings=(
                "Ollama did not report model capabilities (requires Ollama 0.6.4 or newer), "
                "so tool, vision and reasoning support are unknown.",
            ),
        )

    warnings: list[str] = []
    if info.unsupported_capabilities:
        warnings.append(
            "Ollama capability "
            + ", ".join(info.unsupported_capabilities)
            + " is not supported by this provider integration; the model is blocked."
        )
    if info.has_unsupported_task:
        warnings.append(
            "Ollama did not declare exactly one completion or embedding task; the model is blocked."
        )
    if "thinking" not in info.capabilities:
        thinking_since = _ollama_version_at_least(server_version, (0, 9, 0))
        if thinking_since is False:
            warnings.append(
                "Ollama versions before 0.9.0 do not report the thinking capability, "
                "so reasoning support is unknown."
            )
        elif thinking_since is None:
            warnings.append(
                "The Ollama version is unknown and no thinking capability was reported, "
                "so reasoning support is unknown."
            )
    return ModelProbe(
        tools=info.tools,
        reasoning=info.reasoning,
        context_window=info.context_window,
        input_modalities=info.input_modalities,
        warnings=tuple(warnings),
    )


def _model_entries(payload: Any) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload, dict) else payload
    return [entry for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []


def context_from_models(payload: Any, model_id: str) -> int | None:
    """``max_model_len`` of one model in a vLLM or SGLang ``/v1/models`` listing."""
    for entry in _model_entries(payload):
        if entry.get("id") == model_id:
            return _positive_int(entry.get("max_model_len"))
    return None


def find_tool_markup(text: str) -> str | None:
    """The first tool-call marker found in answer text, or ``None``."""
    for marker, _ in _TOOL_MARKUP:
        if marker in text:
            return marker
    return None


#: Parser names stated as fact: checked against the server's own code.
_VERIFIED_PARSERS: Final = frozenset({"deepseekv4"})


def _tool_advice(flavour: str, marker: str | None) -> str | None:
    """The flag to add, or ``None`` for a server without parser CLI flags (Ollama).

    A parser name not checked against the server's docs is offered as an
    example, with a pointer to them, never as the answer.
    """
    flags = TOOL_FLAGS.get(flavour)
    if flags is None:
        return None
    for known, parsers in _TOOL_MARKUP:
        if known == marker and flavour in parsers:
            name = parsers[flavour]
            if name in _VERIFIED_PARSERS:
                return flags.replace("<parser>", name)
            return (
                f"{flags} (e.g. {name}; see {LABELS[flavour]}'s tool-calling docs for your model)"
            )
    return flags


def _error_text(body: Any) -> str:
    if isinstance(body, dict):
        for key in ("error", "message", "detail"):
            value = body.get(key)
            if isinstance(value, dict):
                value = value.get("message")
            if isinstance(value, str):
                return value
    return ""


def analyse_tool_response(flavour: str, status: int, body: Any) -> ModelProbe:
    """Judge the answer to the probe's single tool request.

    * ``tool_calls`` present: tools are supported.
    * Tool-call markup in ``content``: the model wants to call a tool and the
      server's parser is missing. Warned, with the flag to add.
    * A refusal that names the missing flag (vLLM: "requires
      --enable-auto-tool-choice and --tool-call-parser"; llama.cpp: "tools param
      requires --jinja"): the same finding.
    * Anything else: unknown. A model that simply answered in words did not
      show that it cannot call tools, so nothing is claimed.

    Reasoning is noted where it shows for free: a ``reasoning_content`` (vLLM,
    SGLang, DeepSeek) or ``reasoning`` field. ``<think>`` markup in the answer is
    reasoning the server did not separate, and is warned about.
    """
    if status >= 400:
        text = _error_text(body).lower()
        if any(
            hint in text
            for hint in ("tool-call-parser", "enable-auto-tool-choice", "--jinja", "tool choice")
        ):
            flags = TOOL_FLAGS.get(flavour)
            warning = (
                f"The server refused a tool request. Start it with {flags} to use tools."
                if flags
                else "The server refused a tool request."
            )
            return ModelProbe(tools=False, warnings=(warning,))
        return ModelProbe()

    choices = body.get("choices") if isinstance(body, dict) else None
    message = choices[0].get("message") if isinstance(choices, list) and choices else None
    if not isinstance(message, dict):
        return ModelProbe()

    warnings: list[str] = []
    reasoning: bool | None = None
    for key in ("reasoning_content", "reasoning"):
        if isinstance(message.get(key), str) and message[key].strip():
            reasoning = True
    content = message.get("content")
    content = content if isinstance(content, str) else ""

    if any(mark in content for mark in _THINK_MARKUP):
        reasoning = True
        reasoning_flags = REASONING_FLAGS.get(flavour)
        if reasoning_flags:
            warnings.append(
                "The answer contains the model's thinking inline. Start the server with "
                f"{reasoning_flags} so it arrives as reasoning_content."
            )
        else:
            warnings.append(
                "The answer contains the model's thinking inline instead of reasoning_content."
            )

    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        return ModelProbe(tools=True, reasoning=reasoning, warnings=tuple(warnings))

    marker = find_tool_markup(content)
    if marker is not None:
        advice = _tool_advice(flavour, marker)
        if advice:
            warnings.append(
                f"The model wrote a tool call ({marker}) as plain text, so the server's tool-call "
                f"parser is missing. Start it with {advice}."
            )
        else:
            warnings.append(
                f"The model wrote a tool call ({marker}) as plain text instead of structured "
                "tool_calls."
            )
        return ModelProbe(tools=False, reasoning=reasoning, warnings=tuple(warnings))
    return ModelProbe(reasoning=reasoning, warnings=tuple(warnings))


def tool_request(model_id: str) -> dict[str, Any]:
    """The probe's one chat request: non-streaming, tiny, deterministic."""
    return {
        "model": model_id,
        "messages": [
            {"role": "user", "content": "What is the weather in Paris? Use the get_weather tool."}
        ],
        "tools": [_PROBE_TOOL],
        "max_tokens": 128,
        "temperature": 0,
        "stream": False,
    }


# -- the requests --------------------------------------------------------------


def _headers(api_key: str | None) -> dict[str, str]:
    headers = {"accept": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    return headers


async def _get_json(http: Any, url: str, api_key: str | None) -> Any:
    try:
        response = await http.get(url, headers=_headers(api_key), timeout=IDENTITY_TIMEOUT)
        if response.status_code >= 400:
            return None
        return response.json()
    except (httpx.HTTPError, ValueError):
        return None


async def fetch_ollama_show(
    http: Any, root: str, api_key: str | None, model_id: str
) -> dict[str, Any] | None:
    """Read one model's metadata from Ollama's ``POST {root}/api/show``.

    Pure manifest inspection: does not load the model into memory or run
    inference. Returns ``None`` on any HTTP or JSON failure so callers can
    degrade cleanly.
    """
    url = f"{root.rstrip('/')}/api/show"
    headers = {**_headers(api_key), "content-type": "application/json"}
    try:
        response = await http.post(
            url, headers=headers, json={"model": model_id}, timeout=IDENTITY_TIMEOUT
        )
        if response.status_code >= 400:
            return None
        body = response.json()
        return body if isinstance(body, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


async def _probe_ollama_model(
    http: Any,
    base_url: str,
    api_key: str | None,
    model_id: str,
    *,
    server_version: str | None = None,
) -> ModelProbe:
    root = root_url(base_url)
    url = f"{root.rstrip('/')}/api/show"
    headers = {**_headers(api_key), "content-type": "application/json"}
    try:
        response = await http.post(
            url, headers=headers, json={"model": model_id}, timeout=IDENTITY_TIMEOUT
        )
        if response.status_code >= 400:
            return ModelProbe(
                input_modalities=(),
                warnings=(
                    "Could not read Ollama's /api/show metadata; context window, modalities "
                    "and capabilities are unknown. Try again when the server is available.",
                ),
            )
        try:
            body = response.json()
        except ValueError:
            body = None
        return analyse_ollama_show(body, server_version=server_version)
    except httpx.TimeoutException:
        return ModelProbe(
            input_modalities=(),
            warnings=(
                "Ollama's /api/show timed out, so context window, modalities and capabilities "
                "are unknown. Try again when the server is idle.",
            ),
        )
    except httpx.HTTPError:
        return ModelProbe(
            input_modalities=(),
            warnings=(
                "Could not read Ollama's /api/show metadata; context window, modalities "
                "and capabilities are unknown. Try again when the server is available.",
            ),
        )


async def identify(
    http: Any, base_url: str, api_key: str | None, flavour: str
) -> tuple[ServerIdentity, Any]:
    """One request to the server's own identity endpoint (two for SGLang, whose
    ``/server_info`` replaced the deprecated ``/get_server_info``).

    Returns the identity and, when the identity endpoint did not answer, the
    ``/v1/models`` listing read as the fallback, so the caller need not fetch it
    again.
    """
    root = root_url(base_url)
    paths = {
        VLLM: ("/version",),
        SGLANG: ("/server_info", "/get_server_info"),
        LLAMACPP: ("/props",),
        OLLAMA: ("/api/version",),
    }[flavour]
    for path in paths:
        identity = parse_identity(flavour, await _get_json(http, f"{root}{path}", api_key))
        if identity is not None:
            return identity, None
    models = await _get_json(http, f"{base_url.rstrip('/')}/models", api_key)
    return ServerIdentity(flavour_from_models(models)), models


async def _probe_model(
    http: Any, base_url: str, api_key: str | None, flavour: str, model_id: str
) -> ModelProbe:
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {**_headers(api_key), "content-type": "application/json"}
    try:
        response = await http.post(
            url, headers=headers, json=tool_request(model_id), timeout=TOOL_TIMEOUT
        )
        try:
            body = response.json()
        except ValueError:
            body = None
        return analyse_tool_response(flavour, response.status_code, body)
    except httpx.TimeoutException:
        return ModelProbe(
            warnings=(
                "The tool-call check timed out, so tool support is unknown. "
                "Try again when the server is idle.",
            )
        )
    except httpx.HTTPError as exc:
        logger.info("server probe of %s failed: %s", model_id, exc)
        return ModelProbe()


async def probe_server(
    http: Any,
    *,
    base_url: str,
    api_key: str | None,
    flavour: str,
    model_ids: Sequence[str],
    models_payload: Any = None,
) -> ServerProbe:
    """Identify the server, then check each model.

    For vLLM, SGLang and llama.cpp this runs at most :data:`MAX_PROBED_MODELS`
    small chat requests. For Ollama it reads metadata from ``POST /api/show``
    (or reuses ``_ollama_show`` already fetched during catalogue discovery) so
    no model is loaded into VRAM and no inference runs.

    ``models_payload`` is the ``/v1/models`` listing when the caller has it
    already; without one, vLLM and SGLang models get no context window here
    (the listing's own ``max_model_len`` is read by the catalogue parser).
    Never raises: a server that answers nothing yields an empty probe.
    """
    identity, fallback_models = await identify(http, base_url, api_key, flavour)
    warnings: list[str] = []
    if identity.flavour is not None and identity.flavour != flavour:
        warnings.append(
            f"This looks like {LABELS[identity.flavour]}, not {LABELS[flavour]}. "
            "Check the provider's type."
        )
    served = identity.flavour or flavour

    if served == OLLAMA:
        prefetched = (
            models_payload.get("_ollama_show") if isinstance(models_payload, dict) else None
        )
        ollama_gate = asyncio.Semaphore(OLLAMA_SHOW_CONCURRENCY)

        async def one_ollama(model_id: str) -> tuple[str, ModelProbe]:
            cached = prefetched.get(model_id) if isinstance(prefetched, Mapping) else None
            if isinstance(cached, dict):
                return model_id, analyse_ollama_show(cached, server_version=identity.version)
            async with ollama_gate:
                return model_id, await _probe_ollama_model(
                    http,
                    base_url,
                    api_key,
                    model_id,
                    server_version=identity.version,
                )

        ollama_results = await asyncio.gather(*(one_ollama(m) for m in model_ids))
        return ServerProbe(
            server=identity.label, warnings=tuple(warnings), models=dict(ollama_results)
        )

    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(model_id: str) -> tuple[str, ModelProbe]:
        async with gate:
            found = await _probe_model(http, base_url, api_key, served, model_id)
        context = identity.context_window if served == LLAMACPP else None
        if context is None and served in (VLLM, SGLANG):
            context = context_from_models(models_payload or fallback_models, model_id)
        return model_id, ModelProbe(
            tools=found.tools,
            reasoning=found.reasoning,
            context_window=context,
            warnings=found.warnings,
            input_modalities=found.input_modalities,
        )

    results = await asyncio.gather(*(one(m) for m in list(model_ids)[:MAX_PROBED_MODELS]))
    return ServerProbe(server=identity.label, warnings=tuple(warnings), models=dict(results))
