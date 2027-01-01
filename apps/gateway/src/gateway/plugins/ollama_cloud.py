"""Ollama Cloud, the hosted service at ``https://ollama.com``.

An OpenAI-compatible provider with a key, billed per token from configured
prices. It is not an Ollama server of one's own: nothing is free here.
Marco Edoardo Santimaria first contributed the type.

What the hosted service does differently (measured with a key, 2027-01-01):

* **Two lists.** ``/v1/models`` has context windows, input types and reasoning
  levels, beside the ids; ``/api/tags`` says which models call tools, think or
  are decision models. ``fetch_catalogue`` merges them.
* **Requests it refuses.** An assistant message with neither content nor tool
  calls, and ``true`` or ``false`` as a schema directly under ``properties``
  or inside ``anyOf`` in a tool's parameters (``prepare_payload``).
* **The model list is public**, so Test asks ``/api/balance``, which needs the
  key (``probe``).
* **Decision models** answer only on ``/v1/systemone``. Chat returns no
  ``logprobs``, so a chat model cannot stand in as a yes/no judge.

No reply carries a cost: Ollama charges tokens times price, rounded up per
request to 0.00001 USD, and this gateway computes tokens times price.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from gateway.models import ApiSurface
from gateway.plugins.base import DIALECT_SYSTEMONE, DecisionSupport, ProbeResult
from gateway.plugins.generic import GenericOpenAIPlugin

if TYPE_CHECKING:
    import httpx

    from gateway.upstream import OpenAICompatibleUpstream

logger = logging.getLogger(__name__)

_BASE_URL = "https://ollama.com/v1"
_KEYS_PAGE = "https://ollama.com/settings/keys"


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


# -- the model lists -----------------------------------------------------------


def _by_name(items: Any, key: str) -> dict[str, dict[str, Any]]:
    if not isinstance(items, list):
        return {}
    return {
        item[key]: item
        for item in items
        if isinstance(item, dict) and isinstance(item.get(key), str)
    }


def _entry(
    model_id: str, detail: dict[str, Any], capabilities: set[str] | None
) -> dict[str, Any] | None:
    """One model as ``parse_catalogue`` reads it.

    ``capabilities`` is ``None`` when ``/api/tags`` could not be read: then no
    tools are claimed, and a model Ollama lists as not in its API
    (``supported_in_api``: the decision models) is still not offered as chat.
    """
    entry: dict[str, Any] = {"id": model_id}
    if context := detail.get("context_window"):
        entry["context_length"] = context
    decision = (
        "decision" in capabilities
        if capabilities is not None
        else detail.get("supported_in_api") is False
    )
    if capabilities is not None and not decision and "completion" not in capabilities:
        return None  # no route here can call it
    inputs = detail.get("input_modalities")
    if not isinstance(inputs, list) and capabilities is not None:
        inputs = ["text", *(["image"] if "vision" in capabilities else [])]
    if inputs:
        entry["input_modalities"] = inputs
    entry["output_modalities"] = ["text"]
    if decision:
        entry["tags"] = ["Decision"]
        return entry
    levels = detail.get("supported_reasoning_levels")
    efforts = [
        level["effort"]
        for level in (levels if isinstance(levels, list) else [])
        if isinstance(level, dict) and isinstance(level.get("effort"), str)
    ]
    known = capabilities or set()
    entry["supported_features"] = [
        *(["tools"] if "tools" in known else []),
        *(["reasoning"] if "thinking" in known or efforts else []),
    ]
    if efforts:
        entry["reasoning_efforts"] = efforts
    return entry


# -- requests ------------------------------------------------------------------

#: Where a JSON Schema holds further schemas, by how it holds them.
_ONE_SCHEMA = (
    "items",
    "additionalProperties",
    "if",
    "then",
    "else",
    "contains",
    "propertyNames",
)
_SCHEMA_LISTS = ("items", "prefixItems", "anyOf", "oneOf", "allOf")
_NAMED_SCHEMAS = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")


def _clean_schema(schema: Any, *, conditional: bool = False) -> Any:
    """*schema* without the boolean schemas Ollama refuses, as a copy.

    Measured: ``true`` and ``false`` are refused directly under ``properties``
    and inside ``anyOf``, at any depth. They are accepted under ``oneOf``,
    ``allOf``, ``items``, ``additionalProperties``, ``contains``, ``$defs``,
    ``definitions``, ``patternProperties``, and in ``properties`` under ``if``
    or ``then`` (*conditional*). The other places were not measured.

    Only the refused ones are changed, and nothing under ``not``, where a
    rewrite could reverse the meaning. ``true`` means "anything", which ``{}``
    says too. A
    ``false`` property may not be present, which no schema Ollama reads can say:
    it is left out, and out of ``required``. A ``false`` branch of ``anyOf``
    matches nothing and is left out, unless that would leave no branch.
    """
    if not isinstance(schema, dict):
        return schema
    out = dict(schema)

    def clean(item: Any, key: str = "") -> Any:
        return _clean_schema(item, conditional=conditional or key in ("if", "then"))

    for key in _NAMED_SCHEMAS:
        named = schema.get(key)
        if not isinstance(named, dict):
            continue
        if key != "properties" or conditional:
            out[key] = {name: clean(value) for name, value in named.items()}
            continue
        out[key] = {
            name: {} if value is True else clean(value)
            for name, value in named.items()
            if value is not False
        }
        required = schema.get("required")
        gone = {name for name, value in named.items() if value is False}
        if gone and isinstance(required, list):
            out["required"] = [name for name in required if name not in gone]
    for key in _SCHEMA_LISTS:
        if not isinstance(items := schema.get(key), list):
            continue
        if key == "anyOf":
            kept = [{} if item is True else item for item in items if item is not False]
            items = kept or items
        out[key] = [clean(item) for item in items]
    for key in _ONE_SCHEMA:
        if isinstance(item := schema.get(key), dict):
            out[key] = clean(item, key)
    return out


def _clean_tool(tool: Any) -> Any:
    """A tool of any of the three surfaces, with its parameters cleaned."""
    if not isinstance(tool, dict):
        return tool
    out = dict(tool)
    for key in ("parameters", "input_schema"):  # Responses, Messages
        if key in out:
            out[key] = _clean_schema(out[key])
    if isinstance(function := out.get("function"), dict):  # Chat
        out["function"] = _clean_tool(function)
    return out


def _with_content(message: Any) -> Any:
    if (
        isinstance(message, dict)
        and message.get("role") == "assistant"
        and message.get("content") is None
        and not message.get("tool_calls")
    ):
        return {**message, "content": ""}
    return message


# -- the Test button -------------------------------------------------------------


def _is_balance(body: Any) -> bool:
    """Whether ``/api/balance`` answered with a balance, which needs the key."""
    return isinstance(body, dict) and all(
        isinstance(body.get(part), dict) for part in ("included", "purchased")
    )


class OllamaCloudPlugin(GenericOpenAIPlugin):
    """Ollama's hosted models, through its OpenAI-compatible API."""

    name = "ollama_cloud"
    label = "Ollama Cloud (OpenAI-compatible)"
    description = (
        "Ollama's hosted models, OpenAI-compatible, with an Ollama API key. Billed from the "
        "configured prices."
    )
    default_base_url: str | None = _BASE_URL
    requires_api_key = True
    #: The entries ``fetch_catalogue`` builds carry ``reasoning_efforts``.
    catalogue_carries_efforts = True
    #: The provider's names in the public price lists, which a catalogue entry
    #: may override.
    price_file_tag = "ollama"
    models_dev_tag = "ollama-cloud"
    #: System One only, and no judge: chat returns no ``logprobs``.
    decisions = DecisionSupport(paths={DIALECT_SYSTEMONE: "/systemone"})

    async def fetch_catalogue(
        self, http: httpx.AsyncClient, url: str, api_key: str | None
    ) -> dict[str, Any]:
        """``/v1/models`` with what ``/api/tags`` says about each model."""
        from gateway.pricing import CatalogueUnavailable, fetch_catalogue

        payload = await fetch_catalogue(http, url, api_key)
        listed = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(listed, list):
            raise CatalogueUnavailable(f"could not read {url}: no model list in the response")
        details = _by_name(payload.get("models"), "slug")

        tags_url = f"{_origin(url)}/api/tags"
        tags: dict[str, dict[str, Any]] | None = None
        warnings: list[str] = []
        try:
            answer = await fetch_catalogue(http, tags_url, api_key)
            tags = _by_name(answer.get("models") if isinstance(answer, dict) else None, "name")
            if not tags:
                raise CatalogueUnavailable(f"{tags_url} has no model list")
        except CatalogueUnavailable as exc:
            tags = None
            warnings.append(
                f"Could not read {tags_url} ({exc}), so no model is listed with tools. "
                "Try again before you import."
            )
            logger.warning("%s", warnings[0])

        entries = []
        unlisted: list[str] = []
        for item in listed:
            model_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(model_id, str):
                continue
            capabilities: set[str] | None = None
            if tags is not None:
                stated = tags.get(model_id, {}).get("capabilities")
                # Not in the tags at all: as little is known as without them.
                capabilities = set(stated) if isinstance(stated, list) else None
                if capabilities is None:
                    unlisted.append(model_id)
            if entry := _entry(model_id, details.get(model_id, {}), capabilities):
                entries.append(entry)
        if unlisted:
            warnings.append(
                f"{tags_url} does not list {', '.join(unlisted)}, so no tools are listed for "
                "them. Try again before you import."
            )
            logger.warning("%s", warnings[-1])
        result: dict[str, Any] = {"data": entries}
        if warnings:
            result["gateway_warnings"] = warnings
        return result

    def public_price_names(self, model_id: str) -> tuple[str, ...]:
        """The names to look a model up under in the public price lists.

        Ollama lists dated releases (``deepseek-v4.1-flash:1017``) that a list
        may only have without the date. Four digits are a date; a size
        (``:120b``) is another model and stays.
        """
        undated = re.fullmatch(r"(.+):[0-9]{4}", model_id)
        return (model_id, undated[1]) if undated else (model_id,)

    def prepare_payload(self, payload: dict[str, Any], *, surface: ApiSurface) -> dict[str, Any]:
        """Usage on streams, and the two things the hosted service refuses."""
        payload = super().prepare_payload(payload, surface=surface)
        # New lists of new objects: the caller's are reused by failover.
        for key in ("tools", "functions"):
            if isinstance(items := payload.get(key), list):
                payload[key] = [_clean_tool(item) for item in items]
        if surface is ApiSurface.CHAT_COMPLETIONS and isinstance(
            messages := payload.get("messages"), list
        ):
            payload["messages"] = [_with_content(message) for message in messages]
        return payload

    async def probe(
        self, upstream: OpenAICompatibleUpstream, client: httpx.AsyncClient
    ) -> ProbeResult:
        """The address by the model list, the key by ``/api/balance``.

        The list is public, so it says nothing about the key. Both addresses are
        on the provider's own base URL's origin.
        """
        base = upstream.base_url.rstrip("/")
        wrong = "" if base == _BASE_URL else f". Ollama Cloud's address is {_BASE_URL}"
        try:
            listing = await upstream.list_models()
        except Exception as exc:
            return ProbeResult(ok=False, detail=f"could not reach {base}: {exc}{wrong}")
        models = (listing.payload or {}).get("data")
        if listing.status_code >= 300 or not isinstance(models, list):
            hint = " — check the API key" if listing.status_code in (401, 403) else wrong
            return ProbeResult(
                ok=False,
                status_code=listing.status_code,
                detail=f"{base}/models answered {listing.status_code} with no model list{hint}",
            )
        ids = tuple(
            item["id"]
            for item in models
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        )

        def found(said: str) -> ProbeResult:
            return ProbeResult(
                ok=True,
                status_code=listing.status_code,
                detail=f"reachable; the provider offers {len(ids)} model(s){wrong}. {said}",
                model_count=len(ids),
                sample=ids[:5],
            )

        try:
            answer = await upstream.get(f"{_origin(base)}/api/balance")
        except Exception as exc:
            return found(f"The balance could not be read ({exc}), so the key was not checked")
        if answer.status_code in (401, 403):
            reason = (
                f"Ollama refused the API key (401): check it at {_KEYS_PAGE}"
                if answer.status_code == 401
                else "Ollama answered 403: the account is suspended, or the key may not be used"
            )
            return ProbeResult(ok=False, status_code=answer.status_code, detail=reason)
        try:
            checked = answer.status_code == 200 and _is_balance(answer.json())
        except ValueError:
            checked = False
        if not checked:
            return found(
                f"Ollama's balance answered {answer.status_code} with nothing readable, "
                "so the key was not checked"
            )
        return found("The key works")
