"""Plugin lookup.

Same shape as the redaction registry (ADR 0026),
for the same reasons and resolved the same way in
ADR 0032: the plugins we
maintain are in-tree, so they are reviewed and tested with the gateway, and a
deployment can add a counterparty of its own without forking:

```toml
[project.entry-points."llmp.providers"]
my-router = "my_package:MyRouterPlugin"
```

An unknown name is an error naming what *is* available, never a quiet
substitution. Falling back to the generic plugin would be worse than refusing:
the generic one reports no cost and no serving endpoint, so a router configured
by name and silently downgraded would look like a working deployment that had
stopped recording where its money went.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from importlib.metadata import entry_points

from gateway.plugins.anthropic import AnthropicPlugin
from gateway.plugins.base import ProviderPlugin, protocol_of
from gateway.plugins.cortecs import CortecsRouterPlugin
from gateway.plugins.duckduckgo import DuckDuckGoSearchPlugin
from gateway.plugins.edenai import EdenAIPlugin
from gateway.plugins.edenai_search import EdenAISearchPlugin
from gateway.plugins.exa import ExaSearchPlugin
from gateway.plugins.extractor import LocalExtractorPlugin
from gateway.plugins.generic import GenericOpenAIPlugin
from gateway.plugins.jina import JinaSearchPlugin
from gateway.plugins.kokoro import KokoroPlugin
from gateway.plugins.linkup import LinkupSearchPlugin
from gateway.plugins.melious import MeliousPlugin
from gateway.plugins.mistral import MistralPlugin
from gateway.plugins.nebius import NebiusPlugin
from gateway.plugins.ollama_cloud import OllamaCloudPlugin
from gateway.plugins.openai import OpenAIPlugin
from gateway.plugins.openrouter import OpenRouterPlugin
from gateway.plugins.pystino import PystinoPlugin
from gateway.plugins.selfhosted import LlamaCppPlugin, SglangPlugin, VllmPlugin
from gateway.plugins.tensorix import TensorixPlugin

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "llmp.providers"

#: What a provider row gets when it names no plugin. The behaviour the gateway
#: had before plugins existed.
DEFAULT_PLUGIN = "generic"

#: Every plugin is constructed with no arguments. It was briefly otherwise — the
#: generic one took the provider row's declared cost unit — and that parameter
#: went with the column it came from: a plugin that knows its counterparty knows
#: the unit already, and one that does not should not be guessing.
PluginFactory = Callable[[], ProviderPlugin]

_BUILTIN: dict[str, PluginFactory] = {
    "generic": GenericOpenAIPlugin,
    "openai": OpenAIPlugin,
    "anthropic": AnthropicPlugin,
    "mistral": MistralPlugin,
    "nebius": NebiusPlugin,
    "ollama_cloud": OllamaCloudPlugin,
    "melious": MeliousPlugin,
    "edenai": EdenAIPlugin,
    "tensorix": TensorixPlugin,
    "cortecs": CortecsRouterPlugin,
    "openrouter": OpenRouterPlugin,
    "pystino": PystinoPlugin,
    "kokoro": KokoroPlugin,
    # Self-hosted servers: OpenAI-compatible, so quirks and not a new type.
    "vllm": VllmPlugin,
    "sglang": SglangPlugin,
    "llamacpp": LlamaCppPlugin,
    # Not a counterparty: this deployment's own extractor service. Listed
    # here because `providers.plugin` is already the answer to "what kind of
    # thing is behind this row", and a second discriminator for one case
    # would be a second thing to keep in step.
    "extractor": LocalExtractorPlugin,
    # Search backends, which are also not counterparties for inference: they
    # answer `POST /v1/search` and are metered as a count of requests with no
    # rate at all (`plugins/search.py`). Listed here for the same reason the
    # extractor is — `providers.plugin` is already the answer to "what kind of
    # thing is behind this row", and a second registry would be a second thing
    # to keep in step, with a second credential path to get wrong.
    #
    # **Staan is deliberately absent.** It was asked for and cannot be
    # implemented honestly yet: its dearer "for AI" tier is neither a
    # documented request parameter nor reported back, so nothing here could
    # record which tier a search ran at. (Jina stood in this paragraph until
    # its live API guide settled the endpoint shape; it is registered below.)
    # What Staan needs is `SearchPlugin` and a live key, not a change to this
    # file — the protocol is the hook, and adding it is a plugin module and
    # one line here.
    "linkup": LinkupSearchPlugin,
    "exa": ExaSearchPlugin,
    "edenai_search": EdenAISearchPlugin,
    "jina": JinaSearchPlugin,
    # Keyless form+HTML search (`plugins/duckduckgo.py`): the first backend
    # on the form path the search protocol documents, creatable with no
    # credential and metered exactly like the JSON three.
    "duckduckgo": DuckDuckGoSearchPlugin,
}


class UnknownPluginError(ValueError):
    """The configured plugin name resolves to nothing."""


def _discovered() -> dict[str, PluginFactory]:
    """Factories advertised by installed packages.

    One that fails to import is logged and skipped rather than taking the gateway
    down — but only when it is *not* the plugin being asked for. ``resolve``
    raises in that case, because serving a counterparty with the wrong plugin
    means recording its usage wrongly.
    """
    found: dict[str, PluginFactory] = {}
    for entry in entry_points(group=ENTRY_POINT_GROUP):
        try:
            found[entry.name] = entry.load()
        except Exception:
            logger.warning("provider plugin %r failed to load; ignoring", entry.name, exc_info=True)
    return found


def available() -> list[str]:
    return sorted({*_BUILTIN, *_discovered()})


def describe() -> list[dict[str, object]]:
    """Every installed plugin, for the console's provider-type selector.

    Built from the registry rather than written out in the frontend, so
    installing a plugin makes it selectable without a console release — which is
    the point of the entry point existing at all.

    ``billing_modes`` is the list a deployment may actually choose for this
    plugin: pass-through only appears where the plugin asserts its reported
    figure is the counterparty's real charge, so the UI cannot offer a
    configuration the API would then refuse.
    """
    described: list[dict[str, object]] = []
    for name in available():
        try:
            plugin = resolve(name)
        except UnknownPluginError:  # pragma: no cover - available() just listed it
            continue
        modes = ["own_prices"]
        if getattr(plugin, "reports_authoritative_cost", False):
            modes.append("provider_reported")
        described.append(
            {
                "name": plugin.name,
                "label": getattr(plugin, "label", plugin.name),
                "description": getattr(plugin, "description", ""),
                "kind": plugin.kind.value,
                # The provider's type: the API protocol it speaks.
                "protocol": protocol_of(plugin),
                "billing_modes": modes,
                # What a new provider of this type starts on (the operator may
                # change it): a plugin whose counterparty's charge *is* the cost
                # says so.
                "default_billing_mode": getattr(plugin, "default_billing_mode", "own_prices"),
                # The counterparty's public endpoint, where one exists, so the
                # console pre-fills it and creating a Cortecs provider is typing
                # a name and a key. Null for a type whose endpoints vary.
                "default_base_url": getattr(plugin, "default_base_url", None),
                # The endpoints the plugin documents, when there is more than
                # one, so the console can offer the choice as a select instead
                # of a free-text URL. Pairs on the plugin, objects on the wire.
                "base_url_options": [
                    {"url": url, "label": label}
                    for url, label in getattr(plugin, "base_url_options", ())
                ],
                # Keyless unless the plugin says otherwise: a backend with no
                # credential to store must be creatable without one, or the
                # console can only offer it behind a dummy key.
                # Whether a `decision` model can be served through this type
                # (ADR 0100), so the console can say so before a model is made.
                "supports_decisions": getattr(plugin, "decisions", None) is not None,
                "requires_api_key": bool(getattr(plugin, "requires_api_key", True)),
                # A self-hosted server: models import free and the server is probed.
                "self_hosted": bool(getattr(plugin, "self_hosted", False)),
                # A search backend whose models are engines the administrator
                # imports one by one (Eden AI): the only search type Discover
                # can read a model list from.
                "offers_search_models": callable(getattr(plugin, "parse_search_models", None)),
                "reads_generic_list": reads_generic_list(plugin.name),
                "takes_thinking_field": takes_thinking_field(plugin.name),
                "is_default": plugin.name == DEFAULT_PLUGIN,
            }
        )
    return described


def resolve(name: str | None) -> ProviderPlugin:
    """The plugin for *name*, or the generic one when a row names none."""
    wanted = name or DEFAULT_PLUGIN

    # Built-ins win over plugins of the same name, so an installed package cannot
    # silently replace `generic` with something that behaves differently.
    if wanted in _BUILTIN:
        return _BUILTIN[wanted]()

    for entry in entry_points(group=ENTRY_POINT_GROUP):
        if entry.name != wanted:
            continue
        try:
            factory: PluginFactory = entry.load()
        except Exception as exc:
            raise UnknownPluginError(
                f"the provider plugin {wanted!r} is registered by an installed package "
                f"but failed to load: {exc}"
            ) from exc
        return factory()

    # Third-party plugins register under the ENTRY_POINT_GROUP entry point; see
    # ADR 0032. That is how a name reaches the available
    # list, and is not an action for whoever typed the wrong one.
    raise UnknownPluginError(
        f"unknown provider plugin {wanted!r}. Available: {', '.join(available())}."
    )


def reports_speech_cost(name: str | None) -> bool:
    """Whether the named plugin can say what a speech reply cost.

    The reply is audio, so there is no ``usage`` object to carry a charge: only
    a plugin that reads it from the response headers has one. Every other plugin
    reports nothing for speech, whatever it reports elsewhere. An uninstalled
    plugin reports nothing.
    """
    try:
        return hasattr(resolve(name), "read_speech_headers")
    except UnknownPluginError:
        return False


def is_self_hosted(name: str | None) -> bool:
    """Whether the named plugin is a server the administrator runs (vLLM, ...).

    The one place that answers "is a zero price true here": a self-hosted
    provider has no invoice, so zero is its real price (ADR 0008, amendment).
    An uninstalled plugin is not self-hosted.
    """
    try:
        return bool(getattr(resolve(name), "self_hosted", False))
    except UnknownPluginError:
        return False


def reads_generic_list(plugin_name: str | None) -> bool:
    """Whether a type reads its model list the generic way (accepts ``model_list``)."""
    try:
        plugin = resolve(plugin_name)
    except UnknownPluginError:
        plugin = resolve(None)
    own_fetch = callable(getattr(plugin, "fetch_catalogue", None))
    builtin_cat = getattr(plugin, "builtin_catalogue", None)
    has_builtin = callable(builtin_cat) and builtin_cat() is not None
    return not own_fetch and not has_builtin and plugin_name != "openrouter"


def takes_thinking_field(plugin_name: str | None) -> bool:
    """Whether ``thinking_field`` applies to this provider type."""
    try:
        plugin = resolve(plugin_name)
    except UnknownPluginError:
        plugin = resolve(None)
    return protocol_of(plugin) != "anthropic" and plugin_name != "mistral"
