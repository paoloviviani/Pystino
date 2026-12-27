"""The first-party Mistral API.

``GET /v1/models`` says what each model can do, under names of its own
(https://docs.mistral.ai/openapi.yaml, ``BaseModelCard`` and
``ModelCapabilities``, read 2026-12-26): a ``capabilities`` object of booleans
and ``max_context_length``. ``fetch_catalogue`` puts both into the words
``parse_catalogue`` reads. The list carries no price and no output limit;
prices are dated hints copied from Mistral's model pages
(``catalogue_data/providers.d/mistral.yaml``).

Reasoning models answer with ``content`` as a list: ``thinking`` chunks while
they think, then the closing one beside the first ``text`` chunk, then a plain
string when streaming (https://docs.mistral.ai, "reasoning"). OpenAI-compatible
clients refuse the list, so ``shape_reply_message`` turns it into
``reasoning_content`` and a string ``content``; ``prepare_payload`` does the
reverse for the reasoning a client sends back.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from gateway.models import ApiSurface
from gateway.plugins.generic import GenericOpenAIPlugin
from gateway.protocols import REASONING_FIELDS

if TYPE_CHECKING:
    import httpx

#: What clients put reasoning in on an assistant message: the plain-text fields,
#: and OpenRouter's structured copy of the same text, which is dropped.
_DROPPED_FIELDS = (*REASONING_FIELDS, "reasoning_details")

#: Mistral bills its regional endpoints at 1.1 times list price, for input,
#: output, cached reads and cache writes
#: (https://docs.mistral.ai/inference/regional-inference, read 2026-12-26).
_REGIONAL_HOSTS = frozenset({"api.eu.mistral.ai", "api.us.mistral.ai"})
_REGIONAL_FACTOR = Decimal("1.1")

#: The ``reasoning_effort`` values each model takes. The list says only that a
#: model reasons, and the API's own enum is the union over all models: a value
#: from it that a model does not take is refused. So these are the models whose
#: levels Mistral publishes, and no others: a reasoning model that is not here
#: imports with its levels unknown, to be set by hand. From
#: https://docs.mistral.ai/inference/conversations/reasoning (read 2026-12-26) and,
#: for Mistral 5, GLM 5.4 and DeepSeek, which that page leaves out, the model table
#: of Mistral's own agent (mistral-vibe 3.2.9, Apache-2.0,
#: ``vibe/completion_profile/known_models.py``). The two agree where both speak.
_REASONING_EFFORTS: dict[str, tuple[str, ...]] = {
    "mistral-small-2603": ("none", "high"),
    "mistral-medium-3-5": ("none", "high"),
    "mistral-medium-2604": ("none", "high"),
    "mistral-large-4": ("low", "medium", "high"),
    "mistral-large-4-0": ("low", "medium", "high"),
    "zai-glm-5-3": ("low", "high", "max"),
    "zai-glm-5-3-flash": ("low", "high", "max"),
    "zai-glm-5-3-flash-eu": ("low", "high", "max"),
    "zai-glm-5-4": ("low", "high", "max"),
    "zai-glm-5-4-eu": ("low", "high", "max"),
    "mistral-5-nano": ("low", "high", "max"),
    "mistral-5-0-nano": ("low", "high", "max"),
    "mistral-nano-5-0": ("low", "high", "max"),
    "mistral-nano-5-0-2": ("low", "high", "max"),
    "mistral-flash-5-0": ("low", "high", "max"),
    "mistral-flash-5-0-2": ("low", "high", "max"),
    "mistral-5-flash": ("low", "high", "max"),
    "mistral-5-0-flash": ("low", "high", "max"),
    "deepseek-v4-1-flash-1017": ("none", "low", "high", "xhigh", "max"),
}


def _other_names(model: dict[str, Any]) -> list[str]:
    """What else the listed model goes by.

    ``aliases``, and ``name``: on an entry that repeats a model under an alias,
    that is the id of the model it stands for (as Mistral's own agent reads it).
    """
    aliases = model.get("aliases")
    names = [model.get("name"), *(aliases if isinstance(aliases, list) else [])]
    return [name for name in names if isinstance(name, str) and name != model["id"]]


def _reasoning_efforts(model: dict[str, Any]) -> list[str]:
    """The published levels of a listed model, or nothing when unknown.

    Looked up by the entry's other names too, so ``mistral-large-latest`` gets
    the levels of the model it stands for. Names that disagree give nothing.
    """
    found = {
        _REASONING_EFFORTS[name]
        for name in (model["id"], *_other_names(model))
        if name in _REASONING_EFFORTS
    }
    return list(found.pop()) if len(found) == 1 else []


def _catalogue_entry(model: dict[str, Any]) -> dict[str, Any] | None:
    """One ``GET /v1/models`` entry as ``parse_catalogue`` reads it.

    ``None`` for a model that only moderates or classifies: no route here can
    call it, and it used to be offered as a chat model.
    """
    entry: dict[str, Any] = {"id": model["id"]}
    if names := _other_names(model):
        entry["aliases"] = names
    context = model.get("max_context_length")
    capabilities = model.get("capabilities")
    if not isinstance(capabilities, dict):
        # Nothing said about what it is, so nothing claimed.
        entry["context_length"] = context
        return entry

    def can(name: str) -> bool:
        return capabilities.get(name) is True

    # Chat first: a Voxtral chat model can also transcribe, and only the chat
    # route serves everything it does.
    if can("completion_chat"):
        entry["input_modalities"] = [
            "text",
            *(["image"] if can("vision") else []),
            *(["audio"] if can("audio") else []),
        ]
        entry["output_modalities"] = ["text"]
        # A model listed as not reasoning refuses every effort.
        efforts = _reasoning_efforts(model) if can("reasoning") else []
        entry["supported_features"] = [
            *(["tools"] if can("function_calling") else []),
            *(["reasoning"] if can("reasoning") else []),
        ]
        if efforts:
            entry["reasoning_efforts"] = efforts
        entry["context_length"] = context
    elif can("embedding"):
        entry["input_modalities"] = ["text"]
        entry["output_modalities"] = ["embeddings"]
        entry["context_length"] = context
    # The kinds below have no context window worth storing: the field is not
    # optional in Mistral's schema and falls back to 32768.
    elif can("ocr"):
        entry["tags"] = ["OCR"]
        entry["input_modalities"] = ["file", "image"]
        entry["output_modalities"] = ["text"]
    elif can("audio_transcription") or can("audio_transcription_realtime"):
        entry["input_modalities"] = ["audio"]
        entry["output_modalities"] = ["text"]
    elif can("audio_speech"):
        entry["input_modalities"] = ["text"]
        entry["output_modalities"] = ["audio"]
    elif can("moderation") or can("classification"):
        return None
    return entry


class MistralPlugin(GenericOpenAIPlugin):
    """Mistral's own API: an OpenAI-compatible endpoint with its own host.

    Bearer auth and standard usage reporting, which is why it subclasses the
    generic plugin. Two things are its own: how its model list says what a model
    can do (``fetch_catalogue``), and that it refuses unknown fields with 422
    (``extra_forbidden``), including the ``reasoning_content`` that OpenAI-style
    clients send back on earlier assistant messages (``prepare_payload``).
    """

    name = "mistral"
    label = "Mistral (direct)"
    description = "Mistral's own API, OpenAI-compatible. Billed from the configured prices."
    default_base_url: str | None = "https://api.mistral.ai/v1"
    #: Mistral's native live transcription WebSocket
    #: (``/audio/transcriptions/realtime``), translated to the OpenAI Realtime
    #: transcription contract by ``gateway.realtime.mistral`` (ADR 0146).
    realtime_transcription = "mistral"
    #: Read with ``getattr`` by discovery and import: the entries built by
    #: ``fetch_catalogue`` carry ``reasoning_efforts``.
    catalogue_carries_efforts = True
    #: Mistral has no price API: discovery fills the models it lists from the
    #: catalogue entry's dated hints without the tick, as for Anthropic. A
    #: listed model with no hint is offered unpriced, never free.
    price_hints_always = True

    def prepare_payload(self, payload: dict[str, Any], *, surface: ApiSurface) -> dict[str, Any]:
        """Usage on streams; the output limit and earlier reasoning as Mistral takes them."""
        payload = super().prepare_payload(payload, surface=surface)
        if surface is not ApiSurface.CHAT_COMPLETIONS:
            return payload
        # Mistral knows only ``max_tokens`` and refuses the newer name (422). The
        # newer one wins, as in the reservation (`requested_max_output_tokens`).
        limit = payload.pop("max_completion_tokens", None)
        if limit is not None:
            payload["max_tokens"] = limit
        messages = payload.get("messages")
        if isinstance(messages, list):
            # A new list of new messages: the caller's are reused by failover.
            payload["messages"] = [_replay_reasoning(message) for message in messages]
        return payload

    def shape_reply_message(self, message: dict[str, Any]) -> bool:
        """Thinking to ``reasoning_content``, and the text back to a string.

        One ``message`` or streamed ``delta``, edited in place; True if it was.
        A list with parts other than ``thinking`` and ``text`` (references,
        images) stays a list, without the thinking.
        """
        content = message.get("content")
        if not isinstance(content, list):
            return False
        thinking = [part for part in content if _is_thinking(part)]
        rest = [part for part in content if not _is_thinking(part)]
        only_text = all(
            isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            for part in rest
        )
        if not thinking and not only_text:
            return False
        if thought := "".join(_thought(part) for part in thinking):
            before = message.get("reasoning_content")
            message["reasoning_content"] = (before if isinstance(before, str) else "") + thought
        if not only_text:
            message["content"] = rest
        elif text := "".join(part["text"] for part in rest):
            message["content"] = text
        else:
            message["content"] = None
        return True

    def supports_realtime_transcription(
        self, upstream_model: str, stored_features: tuple[str, ...]
    ) -> bool:
        """Only the ``...-realtime-...`` Voxtral models have the live socket.

        The same key serves batch models (``voxtral-mini-latest``) that do not,
        and the name decides, also for a model added by hand; no stored feature
        can turn a batch model live.
        """
        return "realtime" in upstream_model.lower()

    def token_price_factor(self, base_url: str) -> Decimal:
        """What this endpoint charges per token, as a multiple of list price.

        Read with ``getattr`` where discovery fills a price from a list the
        provider's endpoint did not send (a hint, the community file).
        """
        host = (urlsplit(base_url).hostname or "").lower()
        return _REGIONAL_FACTOR if host in _REGIONAL_HOSTS else Decimal(1)

    async def fetch_catalogue(
        self, http: httpx.AsyncClient, url: str, api_key: str | None
    ) -> dict[str, Any]:
        """``GET /models``, each entry reshaped for the parser.

        An alias is an entry of its own in Mistral's list, so ``aliases`` adds
        no rows here.
        """
        from gateway.pricing import CatalogueUnavailable, fetch_catalogue

        payload = await fetch_catalogue(http, url, api_key)
        items = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            raise CatalogueUnavailable(f"could not read {url}: no model list in the response")
        entries = (
            _catalogue_entry(item) for item in items if isinstance(item, dict) and item.get("id")
        )
        return {"data": [entry for entry in entries if entry is not None]}


def _is_thinking(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") == "thinking"


def _thought(part: dict[str, Any]) -> str:
    """The text of a ``thinking`` chunk; its ``reference`` items are not text."""
    items = part.get("thinking")
    if not isinstance(items, list):
        return ""
    texts = (
        item if isinstance(item, str) else item.get("text") if isinstance(item, dict) else None
        for item in items
    )
    return "".join(text for text in texts if isinstance(text, str))


def _replay_reasoning(message: Any) -> Any:
    """An assistant message with its reasoning as a ``thinking`` content part.

    That part, ahead of the text, is how Mistral documents replaying reasoning;
    its assistant message has no field for it. Run after redaction, which reads
    the reasoning fields and not the inside of a thinking part.
    """
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return message
    if not any(name in message for name in _DROPPED_FIELDS):
        return message
    rest = {name: value for name, value in message.items() if name not in _DROPPED_FIELDS}
    reasoning = next(
        (
            value
            for name in REASONING_FIELDS
            if isinstance(value := message.get(name), str) and value
        ),
        None,
    )
    if reasoning is None:
        return rest
    content = message.get("content")
    if content is None or content == "":
        parts = []
    elif isinstance(content, str):
        parts = [{"type": "text", "text": content}]
    elif isinstance(content, list) and not any(
        isinstance(part, dict) and part.get("type") == "thinking" for part in content
    ):
        parts = content
    else:
        return rest
    thinking = {"type": "thinking", "thinking": [{"type": "text", "text": reasoning}]}
    rest["content"] = [thinking, *parts]
    return rest
