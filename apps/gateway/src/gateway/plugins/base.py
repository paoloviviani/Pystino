"""What a counterparty plugin is, and the one rule it must obey.

See ADR 0032. Three ideas
carry the design.

**Providers and routers are different kinds**, distinguished by a single
question: is the endpoint that serves a request determined by the model asked
for, or chosen per request by the counterparty? Fixed is a provider; chosen is a
router. Everything else follows — a router must have the serving endpoint
recorded per request, has model substitution as a real case rather than a
theoretical one, and needs its reconciliation grouped by endpoint.

**A plugin returns facts and never computes money.** It normalises *inputs* —
token counts, which endpoint served, what the counterparty says it charged, what
its catalogue offers — and ``accounting/cost.py`` remains the only code that
multiplies a count by a rate. That holds under both billing modes: where a
deployment bills from the counterparty's figure, the plugin still only *reports*
a number it read and the gateway decides to treat it as the charge. The plugin
multiplies nothing either way.

**Vendor knowledge belongs here rather than in a column.** Three columns on
``providers`` were added reactively, one per discovery — ``auth_scheme`` when
Anthropic's own API refused a bearer token, ``forward_stream_options`` when a
counterparty documented that unknown parameters can narrow its routing pool,
``upstream_cost_unit`` when one turned out to report cost in micro-EUR. Each was
the right local fix and the pattern was the problem: the next counterparty adds
a fourth. ``auth_headers`` and ``prepare_payload`` are where those answers live
now, so a new counterparty is a new plugin rather than a new migration.

The money rule is enforced by these return types rather than by review. There is
nothing here a plugin could return that would let it price a request.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from gateway.accounting.cost import TokenCounts
from gateway.models import ApiSurface

if TYPE_CHECKING:
    import httpx

    from gateway.upstream import OpenAICompatibleUpstream


class ProviderKind(enum.StrEnum):
    """What kind of counterparty stands behind a provider row.

    The original two were distinguished by a single question: is the endpoint
    that serves a request determined by the model asked for, or chosen per
    request by the counterparty? Fixed is a provider; chosen is a router.
    Search and internal are not answers to that question — they are the
    discovery that the counterparty axis has more than inference on it — and
    they stay kinds rather than becoming a second discriminator beside
    ``providers.plugin``, because everything a row of this kind needs (an
    address, a credential, grants, a place in the ledger) is what a provider
    row already is. Mirrored in ``gateway.models`` so the model layer need not
    import the plugin package.
    """

    PROVIDER = "provider"
    ROUTER = "router"
    #: Not an inference endpoint at all: a web-search backend (Linkup, Exa,
    #: Jina, DuckDuckGo).
    #: The third kind docs/web-search-plan.md asked for, and it is a *kind*
    #: rather than a separate table because everything a search backend needs —
    #: an address, a credential encrypted at rest, an activation switch, models
    #: an administrator grants to a group — is what a provider row already is.
    #: What differs is the one thing a row cannot express: the plugin runs a
    #: search instead of a completion, which is `plugins/search.py`.
    SEARCH = "search"
    #: Not a counterparty at all: this deployment's own service, reached over
    #: the compose network. The document extractor is the case
    #: (`plugins/extractor.py`) — a provider row naming it is infrastructure
    #: with a model row so grants, prices and the ledger have something to hang
    #: on, not a catalogue entry a caller picks. Listings therefore hide these
    #: models the way they hide search tiers, and for the same reason: a client
    #: presenting "markitdown" beside the chat models would present plumbing as
    #: a choice. Hiding is presentation, not access — a caller whose grants
    #: reach the model may still ask for it by name, and usage meters to the
    #: ledger exactly as any other model's does.
    INTERNAL = "internal"


@dataclass(frozen=True, slots=True)
class ServedBy:
    """Which endpoint actually ran a request, as the counterparty reported it.

    Only ever populated for a router, because for a provider the answer is
    already the provider. ``model`` is the model *it* says it served, which is
    how substitution is detected — a router may serve something other than what
    was asked for, and the requested model is what we priced.
    """

    endpoint: str | None = None
    model: str | None = None


@dataclass(frozen=True, slots=True)
class ReportedCost:
    """What the counterparty says it charged, in its own unit.

    Three fields, because three separate claims are involved and conflating them
    is how a figure ends up billed from when it should not have been:

    * ``amount`` and ``currency`` — the figure, in the unit it arrived in. Never
      converted. If an upstream bills dollars, this is dollars and stays dollars.

      The unit is the plugin's to know, because nothing in a payload says it:
      the reference router sends ``"cost": 136`` meaning 136 micro-EUR, while
      OpenRouter sends a decimal number of credits, and reading either as the
      other is wrong by a factor of a million. This is why the answer moved out
      of ``providers.upstream_cost_unit`` and in here — a plugin knows its
      counterparty; an operator filling in a form is guessing.
    * ``authoritative`` — whether the plugin asserts this is the counterparty's
      *actual charge* rather than an estimate or an indicative figure. A
      deployment cannot bill from a plugin that does not assert it.
    * ``details`` — the counterparty's own breakdown, kept verbatim. The shape is
      theirs, not ours, so it is not normalised.
    """

    amount: Decimal
    currency: str
    authoritative: bool = False
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CataloguePrice:
    """One model's rates as the counterparty lists them, per Mtok.

    ``sub_provider`` is null for "any endpoint", which is every entry today. A
    router that genuinely prices per endpoint would emit one of these per
    endpoint; the gateway then prefers an exact match over the null row.
    """

    input_per_mtok: Decimal | None = None
    output_per_mtok: Decimal | None = None
    cache_read_per_mtok: Decimal | None = None
    cache_write_per_mtok: Decimal | None = None
    per_image: Decimal | None = None
    currency: str = "EUR"
    sub_provider: str | None = None


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """What a plugin's own connectivity check found.

    The admin "Test" button used to mean one thing — ``GET /models`` — for every
    provider, which is wrong for a counterparty that never serves such a route:
    the local extractor answers only ``/healthz``, ``/extract`` and ``/detect``,
    and a search backend has no catalogue at all. Each plugin now says how it
    tests itself, and this is the shape it says it in — the same one
    ``ProviderTestResponse`` renders, minus ``latency_ms``, which is measured
    once around the whole call rather than reimplemented per plugin.
    """

    ok: bool
    detail: str
    status_code: int | None = None
    model_count: int | None = None
    #: A handful of results, as evidence the probe reached something real: model
    #: ids for an OpenAI-compatible provider, result titles for a search backend.
    sample: tuple[str, ...] = ()


#: The two decision dialects (the decision counterpart of the two chat
#: protocols below): Cortecs's ``input`` + ``questions`` array, and System One's
#: ``state`` + ``questions`` object.
DIALECT_DECISIONS = "decisions"
DIALECT_SYSTEMONE = "systemone"


#: The body fields a router (OpenRouter's shape) reads to choose who serves a
#: request: a model list for fallback, provider preferences, a route mode. They
#: are the deployment's policy, so a caller's are dropped before the request
#: leaves unless the plugin lists them in ``caller_routing_fields`` (optional on
#: a plugin, read with ``getattr``, like ``decisions``; empty means none).
ROUTER_ROUTING_FIELDS: tuple[str, ...] = ("models", "provider", "route")


@dataclass(frozen=True, slots=True)
class DecisionSupport:
    """What a plugin knows about serving decision models (ADR 0100).

    Optional on a plugin, read with ``getattr(plugin, "decisions", None)``: a
    plugin without it cannot serve a ``decision`` model, which is how a
    deployment learns, when the model is created, that the provider behind it
    has no such endpoint. Not part of ``ProviderPlugin`` for the same reason
    ``base_url_options`` is not: an installed plugin written before this
    existed must keep satisfying the protocol.

    The core knows the two dialects and translates between them; what is
    the plugin's is which ones the provider speaks, where, and which of the
    body's fields are the provider's own routing settings.
    """

    #: The decision dialects this provider speaks natively, each with its
    #: upstream path (``{"decisions": "/decisions"}``): ``"decisions"`` is
    #: ``input`` + a ``questions`` array, ``"systemone"`` is ``state`` + a
    #: ``questions`` object. A request in one of them is forwarded unchanged to
    #: its path; any other is translated to the first listed and back
    #: (``gateway.translate.decisions``).
    paths: Mapping[str, str]
    #: Whether the provider can answer ``predicate`` questions by asking a yes/no
    #: chat model (a *judge*: Granite Guardian, Qwen3Guard) and reading the
    #: log-probabilities of its yes and no, which is how a provider with no
    #: decision API of its own serves a ``decision`` model: any OpenAI-compatible
    #: server that returns ``logprobs`` (vLLM, SGLang, llama.cpp). It is used only
    #: when ``paths`` is empty (``gateway.translate.judge``).
    judge: bool = False
    #: Body fields that choose providers, regions, quantisations or fallbacks.
    #: They are the deployment's settings (the provider row), as for chat, so a
    #: caller sending one is refused with a 400 naming the field instead of
    #: being allowed to route around a policy the deployment set, an
    #: EU-only deployment's first. A field whose value is ``null`` counts as
    #: absent and is dropped.
    routing_fields: tuple[str, ...] = ()
    #: Send a System One request's ``state`` as ``{"text": <string>}``: a string
    #: wrapped as is, an object or array serialised to JSON text first. For a
    #: provider whose ``state`` handling reads a bare string, or an object with
    #: other keys, as something to interpret (Eden AI refuses ``s3://`` and
    #: ``gs://`` anywhere in it as a file reference, measured 2026-12-21) but
    #: leaves a lone ``text`` key alone as the free text it is. Applied to the
    #: outgoing wire only, after translation and redaction, so what is counted
    #: and reserved is still the caller's own text. The default sends ``state``
    #: as it is, which is what a plugin written before this field gets.
    state_as_text: bool = False


def bearer_headers(credential: str) -> dict[str, str]:
    """``Authorization: Bearer`` — what every OpenAI-compatible endpoint wants.

    Shared by the plugins that agree rather than copied into each, so the day one
    of them needs to differ, the difference is a deliberate override and visible
    as one.
    """
    return {"authorization": f"Bearer {credential}"}


#: The two API protocols a provider can speak, which is the whole of a
#: provider's *type*. Everything else a plugin knows (Cortecs, OpenRouter) is a
#: quirk of a counterparty on top of the OpenAI protocol, not a third type.
PROTOCOL_OPENAI = "openai"
PROTOCOL_ANTHROPIC = "anthropic"


def protocol_of(plugin: object) -> str:
    """``"openai"`` or ``"anthropic"``. Read with ``getattr``, so a plugin that
    does not say (every third-party one written before this existed) is the
    OpenAI protocol."""
    value = getattr(plugin, "protocol", PROTOCOL_OPENAI)
    return PROTOCOL_ANTHROPIC if value == PROTOCOL_ANTHROPIC else PROTOCOL_OPENAI


#: The ``supported_features`` entry that says a transcription model has a native
#: live mode, usable on ``GET /v1/realtime?intent=transcription`` (ADR 0146).
#: Never typed by hand: it is computed from the plugin (see
#: :func:`realtime_transcription_adapter`) and, for a Pystino upstream, read from
#: that upstream's own listing.
REALTIME_TRANSCRIPTION = "realtime_transcription"


def realtime_transcription_adapter(
    plugin: object, upstream_model: str | None, stored_features: Sequence[str] = ()
) -> str | None:
    """The live-transcription adapter that serves this model, or ``None``.

    A plugin opts in with a ``realtime_transcription`` attribute naming its
    adapter (``"mistral"``, ``"pystino"``) and may refine it per model with
    ``supports_realtime_transcription(upstream_model, stored_features)``: Mistral
    has live models and batch models under one key, so the model name decides;
    a Pystino upstream says so in its listing, which discovery stored as a
    feature. A plugin that names no adapter is never live, whatever a feature
    list says (no emulation: owner decision, 2026-12-17). Read with ``getattr``
    like every optional plugin facility.
    """
    adapter = getattr(plugin, "realtime_transcription", None)
    if not adapter or not upstream_model:
        return None
    check = getattr(plugin, "supports_realtime_transcription", None)
    if check is not None and not check(upstream_model, tuple(stored_features)):
        return None
    return str(adapter)


def shape_reply(plugin: object, payload: object) -> bool:
    """Put a chat completion reply, whole or one streamed chunk, into the shape
    the rest of the gateway reads. True when anything changed.

    For a provider whose replies are not quite OpenAI's (Mistral's reasoning
    models answer with a list as ``content``). A plugin opts in with
    ``shape_reply_message(message) -> bool``, which edits one ``message`` or
    ``delta`` in place; a plugin without it changes nothing. Read with
    ``getattr`` like every optional plugin facility. Applied before anything
    reads the reply: accounting, redaction's restore, citation shifting.
    A payload that is not shaped like a reply is left alone.
    """
    shape = getattr(plugin, "shape_reply_message", None)
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if shape is None or not isinstance(choices, list):
        return False
    changed = False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        for key in ("message", "delta"):
            if isinstance(part := choice.get(key), dict) and shape(part):
                changed = True
    return changed


@runtime_checkable
class ProviderPlugin(Protocol):
    """Everything the gateway needs to know that is specific to a counterparty."""

    name: str
    #: A human name for the console's type selector. The plugin *is* the
    #: provider type as far as an operator is concerned, so this is the label
    #: they choose from.
    label: str
    #: One or two sentences on what picking this type means for billing — the
    #: thing an operator is actually deciding. Rendered verbatim under the
    #: console's type selector, so it wants that register: declarative, third
    #: person, one fact per clause. Not "the prices you set" — the reader is
    #: choosing between types, not being addressed.
    description: str
    kind: ProviderKind
    #: ``"openai"`` (the default, so a plugin may omit it) or ``"anthropic"``:
    #: the API protocol this provider speaks. Chat completions to an
    #: ``anthropic`` provider are served over its native Messages API.
    #: Read through :func:`protocol_of`, not directly.
    #: The counterparty's public endpoint, when it has one worth pre-filling.
    #: Optional — a plugin for self-hosted endpoints (vLLM, Ollama) has no
    #: meaningful default, and ``None`` reads as that. Read with ``getattr`` at
    #: the call sites, so an installed plugin omitting the attribute entirely
    #: behaves the same as one declaring ``None``.
    default_base_url: str | None
    #: The endpoints the counterparty documents for this API, when there is
    #: more than one: ``(url, label)`` pairs, the default first, each stored
    #: without a trailing slash. The console offers them as a constrained
    #: choice instead of a free-text URL field — for a decision with exactly
    #: two documented values, free text is a typo waiting to happen. Where
    #: the choice exists is vendor knowledge, so it lives here rather than in
    #: the console, the same way ``default_base_url`` does. Optional, read
    #: with ``getattr``: a plugin omitting it offers no choice, and its
    #: ``default_base_url`` is the whole of the answer.
    base_url_options: tuple[tuple[str, str], ...]
    #: Whether this plugin's ``read_reported_cost`` asserts the counterparty's
    #: *actual charge* rather than an indicative number. Declared rather than
    #: probed, so a deployment can be stopped from selecting pass-through
    #: billing against a plugin that cannot make the claim — before a request is
    #: ever made, not after an invoice is wrong.
    reports_authoritative_cost: bool

    # -- shaping a request --------------------------------------------------

    def auth_headers(self, credential: str) -> Mapping[str, str]:
        """How this counterparty wants the credential presented.

        Called with the decrypted key, so it is never logged and never stored.
        Returns an empty mapping for an endpoint that needs none — a local vLLM
        or Ollama usually does not.

        This replaced ``providers.auth_scheme``. The two known answers are a
        bearer token and Anthropic's ``x-api-key``, and the reason it is per
        counterparty rather than per route is that the reference router serves
        ``/v1/messages`` with bearer like everything else (ADR 0030).
        """
        ...

    def prepare_payload(self, payload: dict[str, Any], *, surface: ApiSurface) -> dict[str, Any]:
        """The body as this counterparty wants it, given the body we would send.

        Called after redaction and after the upstream model name is substituted,
        so what arrives here is the request as it would go out. A plugin adds
        only what its counterparty needs; whatever the *client* set is already in
        the payload and must survive, because forwarding exactly what was sent —
        including parameters this gateway knows nothing about — is what keeps a
        model's behaviour the caller's business (ADR 0028).

        This replaced ``providers.forward_stream_options``. Mutating in place is
        allowed; the return value is what is sent.
        """
        ...

    # -- reading a response: facts only ------------------------------------

    def read_usage(self, usage: dict[str, Any] | None, *, surface: ApiSurface) -> TokenCounts:
        """Token counts from a usage object.

        Where the two prompt conventions and the several cache-token spellings
        are resolved. Returns counts; computes no money.
        """
        ...

    def read_served_by(
        self, payload: dict[str, Any] | None, headers: Mapping[str, str]
    ) -> ServedBy | None:
        """Which endpoint ran this, if the counterparty says.

        Given both the body and the headers because counterparties disagree
        about where they put it: some name it in the body, and the reference
        router names it **only** in a response header.
        """
        ...

    def read_reported_cost(self, usage: dict[str, Any] | None) -> ReportedCost | None:
        """What the counterparty says it charged, or None if it does not say."""
        ...

    def builtin_catalogue(self) -> dict[str, Any] | None:
        """A catalogue this plugin can answer from itself, or ``None``.

        ``None`` for every counterparty on the internet: what it offers is a
        question only it can answer, and the gateway asks over HTTP. A plugin
        that *is* the thing being served knows already, and asking the network
        would mean asking a service with no such endpoint.

        Part of the protocol rather than duck-typed, because "can you answer
        this yourself" is a fact about a counterparty and facts are what a
        plugin is for (ADR 0032). The payload is in the shape
        ``parse_catalogue`` reads, so a built-in answer is parsed, priced and
        kind-detected by exactly the code a fetched one is.
        """
        ...

    def catalogue_tag_all(self) -> str | None:
        """The tag value that asks this counterparty for its whole catalogue.

        Some counterparties slice their catalogue by a tag and *default* the
        filter when none is sent — the reference router ships ``tag=Instruct``
        unless told otherwise, which is how whole kinds of model sat unseen
        (AGENTS.md). Where such a counterparty also recognises a value meaning
        "everything", this returns it, so the tag vocabulary the discovery
        dialog offers can be read from one live fetch instead of a list
        compiled by hand — a compiled list goes stale the first time the
        counterparty adds a tag.

        ``None`` — the default — for a counterparty with no tag filter and for
        one whose "everything" spelling is unmeasured: guessing a sentinel
        against a live API is how ``tag=All`` returns an empty catalogue while
        ``tag=all`` does not (2026-09-14,
        ``scripts/check_cortecs_catalogue_tags.py``). Read with ``getattr`` at
        the call site, so an installed plugin omitting the method entirely
        behaves the same as one declaring ``None``.
        """
        ...

    async def probe(
        self, upstream: OpenAICompatibleUpstream, client: httpx.AsyncClient
    ) -> ProbeResult:
        """Check that this row works, the way its own counterparty is actually
        served — never assuming every provider answers ``GET /models``.

        ``upstream`` carries this row's credential and base URL exactly as a
        real request would build them, so a probe through it exercises the
        stored key and not a retyped one. ``client`` is the same throwaway
        HTTP client, offered directly for a probe that is not a JSON call
        ``upstream`` already knows how to make — the local extractor's
        ``/healthz`` and raw-bytes ``/extract`` are the case that needs it.

        Read with ``getattr`` at the call site (``OpenAICompatibleUpstream.probe``),
        so a plugin omitting this — including every third-party one written
        before it existed — falls back to the original check, ``list_models()``,
        which is right for an OpenAI-compatible counterparty and wrong for
        exactly two kinds already in this file: the local extractor, which
        serves no such route at all, and a search backend, whose catalogue
        does not exist because a search backend is not an inference endpoint.
        """
        ...
