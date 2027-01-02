"""Wire schemas.

Two different philosophies live here on purpose.

The ``/v1`` surface is a **proxy**, so its request model is permissive:
``extra="allow"`` keeps every parameter we do not care about (``temperature``,
``tools``, ``response_format``, whatever a provider added last week) and forwards
it untouched. A gateway that validated the full OpenAI schema would reject valid
requests every time a provider shipped a new field, and would need a release to
catch up. We validate only what we must act on.

The management surface is ours, so it is strict.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    SecretStr,
    field_validator,
    model_validator,
)

from gateway.config import PolicyDefinition, RedactionPolicy
from gateway.pagination import Page
from gateway.plugins import registry as plugin_registry
from gateway.response_model import ResponseModel

if TYPE_CHECKING:
    from gateway.redaction import RedactionOutcome as RedactionOutcomeLike
else:  # pragma: no cover - runtime only needs the name to exist
    RedactionOutcomeLike = Any


def _plain_decimal(value: Decimal | None) -> str | None:
    """A money amount as digits, never in scientific notation.

    `Numeric(24,12)` round-trips a zero as `Decimal("0E-12")`, and both of the
    obvious renderings of that are wrong where it lands: a spreadsheet cell
    reading `0E-12`, and a UI that strips the sign and shows `0E12.00`. Neither
    is a rounding error anybody notices in review — the number is *zero* — but
    the same path carries every other price, so it is fixed at the boundary
    rather than in each consumer.

    `format(value, "f")` is exact and never returns an exponent.
    """
    return None if value is None else format(value, "f")


#: A `Decimal` that serialises to a plain decimal string. Money stays a string
#: end to end — parsing it into a float anywhere would reintroduce binary
#: floating point at the last moment.
Money = Annotated[Decimal, PlainSerializer(_plain_decimal, return_type=str, when_used="json")]


#: Lower-cased, deduplicated and sorted, so that re-importing a model is
#: visibly a no-op rather than a change nobody made. Validated as *shape*, not
#: as vocabulary: the reference provider documents `supported_features` as an
#: open set, and rejecting a value it added last week would make discovery fail
#: on exactly the models an operator most wants to hear about (ADR 0031).
Capabilities = Annotated[
    list[str],
    AfterValidator(
        lambda items: sorted({str(item).strip().lower() for item in items if str(item).strip()})
    ),
]


#: The efforts a model may carry as its default (``models.default_reasoning_effort``).
#: The union of what the OpenAI-compatible servers accept: ``none`` turns thinking
#: off where the upstream has a switch, ``xhigh`` and ``max`` are the newest tiers.
#: What happens to an upstream error on a routed alias (`gateway.route_policy`).
ErrorMode = Literal["standard", "passthrough", "all"]

ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]

#: What a model may declare it accepts (``models.reasoning_efforts``): the same
#: tiers plus ``off``, the word vLLM uses where others say ``none``.
ReasoningEffortChoice = Literal["off", "none", "minimal", "low", "medium", "high", "xhigh", "max"]


def _declared_efforts(value: list[str] | None) -> list[str] | None:
    """Deduplicate, keeping order; an empty list means unknown, so it is null."""
    if not value:
        return None
    return list(dict.fromkeys(value))


class ChatCompletionRequest(BaseModel):
    """Only the fields the gateway itself reasons about; the rest passes through."""

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    model: str
    messages: list[dict[str, Any]]
    stream: bool = False
    stream_options: dict[str, Any] | None = None
    # Both spellings are in the wild; the newer one wins where both appear.
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    n: int | None = None

    def as_messages(self) -> list[dict[str, Any]]:
        """The messages, then the text of ``prediction``, so redaction sees it all.

        A prediction is what the caller expects the answer to be, usually a file
        being edited: as sensitive as the messages. It is last, so that
        ``split_messages`` can take it off again.
        """
        prediction = self._predicted()
        if prediction is None:
            return self.messages
        return [*self.messages, {"role": "assistant", "content": prediction["content"]}]

    def split_messages(
        self, screened: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Undo ``as_messages``: the messages, and the screened ``prediction`` if any."""
        prediction = self._predicted()
        if prediction is None:
            return screened, None
        return screened[:-1], {**prediction, "content": screened[-1]["content"]}

    def _predicted(self) -> dict[str, Any] | None:
        prediction = (self.model_extra or {}).get("prediction")
        if isinstance(prediction, dict) and prediction.get("content"):
            return prediction
        return None

    def client_wants_usage(self) -> bool:
        """Whether the *client* asked for a usage frame.

        We always ask the upstream for one, so this decides whether the frame is
        forwarded or stripped on the way back out.
        """
        options = self.stream_options or {}
        return bool(options.get("include_usage"))

    def requested_max_output_tokens(self, default: int) -> int:
        """Upper bound on completion length, for the pre-call reservation."""
        for value in (self.max_completion_tokens, self.max_tokens):
            if value is not None and value > 0:
                return value
        return default

    def choice_count(self) -> int:
        return self.n if self.n and self.n > 0 else 1


class EmbeddingRequest(BaseModel):
    """Only the fields the gateway acts on; the rest passes through.

    Same philosophy as ChatCompletionRequest: a gateway that validated the full
    schema would reject valid requests every time a provider shipped a field.
    ``encoding_format``, ``dimensions`` and any routing parameters are forwarded
    untouched for the provider to interpret.
    """

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    model: str
    # A single string or a batch. Token arrays (OpenAI allows list[int]) are not
    # accepted: they cannot be redacted, and forwarding pre-tokenised text would
    # be a hole in the redaction layer (ADR 0028).
    input: str | list[str]

    def texts(self) -> list[str]:
        return [self.input] if isinstance(self.input, str) else list(self.input)


class RerankRequest(BaseModel):
    """``POST /v1/rerank``: the Cohere and Jina shape.

    Only what the gateway acts on is declared; other fields pass through. The
    documents are strings or ``{"text": ...}`` objects (both spellings are in
    use), and are sent upstream as plain strings, which every reranker takes.
    """

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    model: str
    query: str
    documents: list[str | dict[str, Any]]
    top_n: int | None = None
    return_documents: bool | None = None


class DecisionsRequest(BaseModel):
    """``POST /v1/decisions`` and ``POST /v1/systemone`` (ADR 0100).

    Typed questions about a text. Two formats arrive here and each is answered
    in kind: the ``input`` form (``input`` a string or messages, ``questions``
    an array of predicate, choice and score questions) and the System One form
    (``state``, ``questions`` an object keyed by the caller's ids). Only what
    the gateway acts on is declared; the rest, question bodies included,
    passes through for the provider to validate, because a gateway that
    re-validated a beta schema would refuse valid requests each time the
    provider added a question type (it already has: OpenRouter has a ``box``
    question). ``extra="allow"`` keeps the routing fields visible so the route
    can refuse them by name.
    """

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    model: str
    input: Any = None
    state: Any = None
    questions: Any = None

    def format(self) -> Literal["input", "state"] | None:
        """Which of the two formats this body is, or None when it is neither or both.

        Presence is what decides it, not value: ``state: ""`` is a System One
        request about an empty text, and ``input: null`` is no input.
        """
        has_input = "input" in self.model_fields_set and self.input is not None
        has_state = "state" in self.model_fields_set and self.state is not None
        if has_input == has_state:
            return None
        return "input" if has_input else "state"


class ResponsesRequest(BaseModel):
    """``POST /v1/responses``.

    Same passthrough philosophy as the chat request: only the fields the
    gateway acts on are declared, and ``extra="allow"`` forwards the rest —
    ``reasoning``, ``text``, ``tools`` and whatever a provider added last week.
    """

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    model: str
    #: A bare string, or a list of items. The items are usually chat-shaped
    #: messages but may be tool outputs or content-part objects.
    input: str | list[dict[str, Any]]
    instructions: str | None = None
    stream: bool = False
    max_output_tokens: int | None = None
    # Declared so the route can refuse them; see the module docstring for why.
    previous_response_id: str | None = None
    store: bool = False

    def as_messages(self) -> list[dict[str, Any]]:
        """The input as chat-shaped messages, for redaction and counting.

        Items that are not messages — tool outputs, function-call results — are
        passed through as-is so redaction can still walk their text, and are
        put back in place afterwards. Dropping them would under-count the
        prompt and, worse, leave un-redacted text on the wire.
        """
        # `instructions` is a system prompt by another name, so it is screened
        # like one: first, as a system message, and split off again afterwards.
        prefix = self._instruction_messages()
        # Last, each as a message of its own: what a caller fills a stored prompt
        # with is prompt text too.
        suffix = [{"role": "user", "content": value} for value in self._variables().values()]
        if isinstance(self.input, str):
            return [*prefix, {"role": "user", "content": self.input}, *suffix]
        return [*prefix, *(dict(item) for item in self.input if isinstance(item, dict)), *suffix]

    def _variables(self) -> dict[str, Any]:
        """The variables of ``prompt``, a prompt stored at the provider."""
        prompt = (self.model_extra or {}).get("prompt")
        variables = prompt.get("variables") if isinstance(prompt, dict) else None
        return variables if isinstance(variables, dict) else {}

    def _instruction_messages(self) -> list[dict[str, Any]]:
        if isinstance(self.instructions, str) and self.instructions:
            return [{"role": "system", "content": self.instructions}]
        return []

    def upstream_payload(
        self, outcome: RedactionOutcomeLike, *, upstream_model: str
    ) -> dict[str, Any]:
        payload = self.model_dump(exclude_unset=True)
        payload["model"] = upstream_model
        # Returned in the shape it arrived in: a caller who sent a string gets
        # a string. Wrapping it in a list would change what the provider sees
        # and, for some, how it is templated.
        split = len(self._instruction_messages())
        if split and outcome.messages:
            payload["instructions"] = str(outcome.messages[0].get("content") or "")
        rest = outcome.messages[split:]
        if variables := self._variables():
            values = [message["content"] for message in rest[-len(variables) :]]
            rest = rest[: -len(variables)]
            payload["prompt"] = {
                **payload["prompt"],
                "variables": dict(zip(variables, values, strict=True)),
            }
        if isinstance(self.input, str):
            first = rest[0] if rest else {}
            payload["input"] = str(first.get("content") or "")
        else:
            payload["input"] = rest
        # Never forwarded: both are refused by the route, and leaving a default
        # in the payload would send `store: false` to a provider that has no
        # such field.
        payload.pop("previous_response_id", None)
        payload.pop("store", None)
        return payload


class MessagesRequest(BaseModel):
    """``POST /v1/messages`` — Anthropic's shape.

    ``max_tokens`` is required by that API and is not given a default here: a
    gateway that invented one would silently truncate answers, and the error
    from omitting it is clear.
    """

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    model: str
    messages: list[dict[str, Any]]
    max_tokens: int
    system: str | list[dict[str, Any]] | None = None
    stream: bool = False

    def as_messages(self) -> list[dict[str, Any]]:
        """Messages plus the system prompt, so redaction sees all the text.

        The system prompt is prepended as a message rather than redacted
        separately because it is prompt text like any other — a name in a
        system prompt is exactly as sensitive as one in a user turn.
        """
        prefix: list[dict[str, Any]] = []
        if isinstance(self.system, str) and self.system:
            prefix.append({"role": "system", "content": self.system})
        elif isinstance(self.system, list):
            for part in self.system:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    prefix.append({"role": "system", "content": part["text"]})
        return prefix + [dict(message) for message in self.messages]

    def system_message_count(self) -> int:
        if isinstance(self.system, str) and self.system:
            return 1
        if isinstance(self.system, list):
            return sum(
                1
                for part in self.system
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        return 0

    def upstream_payload(
        self, outcome: RedactionOutcomeLike, *, upstream_model: str
    ) -> dict[str, Any]:
        payload = self.model_dump(exclude_unset=True)
        payload["model"] = upstream_model

        split = self.system_message_count()
        system_parts = [str(m.get("content") or "") for m in outcome.messages[:split]]
        payload["messages"] = outcome.messages[split:]

        # Put the system prompt back in the shape it arrived in.
        if isinstance(self.system, str):
            payload["system"] = system_parts[0] if system_parts else ""
        elif isinstance(self.system, list):
            rebuilt: list[dict[str, Any]] = []
            index = 0
            for part in self.system:
                copied = dict(part) if isinstance(part, dict) else part
                if isinstance(copied, dict) and isinstance(copied.get("text"), str):
                    copied["text"] = system_parts[index] if index < len(system_parts) else ""
                    index += 1
                rebuilt.append(copied)
            payload["system"] = rebuilt
        return payload


class OcrDocument(BaseModel):
    """The document to read, in the shape Cortecs and Mistral both accept.

    Two forms, and the difference is not cosmetic — it decides whether this
    deployment ever sees the bytes:

    * ``document_url`` / ``image_url`` pointing at an address. The *provider*
      fetches it, so the document never passes through the gateway, and nothing
      here can inspect or redact it. That is a property of the request, not a
      gap to fix: we cannot read what we never receive.
    * a ``data:`` URI in either field, which is the document itself. That one we
      hold, and it is the form local extraction and inspection can act on.
    """

    model_config = ConfigDict(extra="allow")

    #: ``document_url`` or ``image_url``. Passed through as the provider's own
    #: discriminator rather than reinterpreted.
    type: str
    document_url: str | None = None
    image_url: str | None = None

    def location(self) -> str:
        """Wherever the document is, whichever field carries it."""
        return self.document_url or self.image_url or ""

    def inline_bytes(self) -> tuple[bytes, str] | None:
        """``(data, media type)`` when the document travelled with the request.

        ``None`` for an address, which is the case where the provider does the
        fetching and there is nothing local to read.
        """
        location = self.location()
        if not location.startswith("data:"):
            return None
        header, _, encoded = location.partition(",")
        if not encoded:
            return None
        media_type = header[5:].split(";")[0] or "application/octet-stream"
        if ";base64" not in header:
            # A plain data: URI is percent-encoded text, not a document anyone
            # sends an OCR model. Treated as absent rather than guessed at.
            return None
        import base64
        import binascii

        try:
            return base64.b64decode(encoded, validate=True), media_type
        except (binascii.Error, ValueError):
            return None


def _page_range_count(value: str) -> int:
    """The inclusive page count of a Mistral/Cortecs range string, ``"0-5"`` -> 6.

    Parsed here, at the boundary, rather than left for the reservation math to
    do its own thing with the raw string: ``len("0-5")`` is 3, and would
    silently reserve the wrong number of pages for every range whose printed
    length differs from its page count — worse the wider the range gets. A
    malformed value is refused with a plain message instead of reaching
    admission as a confusing arithmetic result.
    """
    parts = value.split("-")
    if len(parts) != 2 or not all(part.strip().isdigit() for part in parts):
        raise ValueError(
            f"'pages' range must look like '<start>-<end>' with non-negative "
            f"integers, got {value!r}"
        )
    start, end = (int(part.strip()) for part in parts)
    if end < start:
        raise ValueError(f"'pages' range end must not be before its start, got {value!r}")
    return end - start + 1


class PageImagesRequest(BaseModel):
    """Ask the local extractor for pictures of the PDF pages that have no text."""

    #: Clamped to 50 on the way out; a larger value is not an error.
    max_pages: int = Field(default=20, ge=1)
    #: Longer side of each picture in pixels, clamped to 2048.
    long_side: int = Field(default=1280, ge=1)


class OcrRequest(BaseModel):
    """``POST /v1/ocr`` — the Cortecs and Mistral shape.

    Same passthrough philosophy as every other ``/v1`` request model: the fields
    the gateway acts on are declared and the rest is forwarded, because the
    option set here is long and provider-specific (``table_format``,
    ``include_blocks``, ``confidence_scores_granularity``, the annotation
    formats, and the routing preferences ``eu_native`` and
    ``allow_zero_data_retention``). A gateway that validated all of it would
    reject valid requests every time the counterparty added a field.
    """

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    model: str
    document: OcrDocument
    #: Which pages to read, when the caller wants a subset: a list of 0-based
    #: indices, or an inclusive range string ("0-5") in the same shape Mistral
    #: and Cortecs both document. Declared because it bounds the bill: the page
    #: count is otherwise unknown until the response.
    pages: list[int] | str | None = None
    #: Ask the provider to return page images alongside markdown. Declared
    #: rather than left to ``extra="allow"`` so it is a documented part of the
    #: contract instead of a stray that happens to be forwarded: the local
    #: extractor accepts it and always answers with no images, which is a
    #: known behaviour rather than a silently ignored request.
    include_image_base64: bool | None = None
    #: Local extractor only: pictures of the PDF pages that have no text, so a
    #: vision model can read the scan; a PDF with any such page answers 200
    #: instead of refusing. Declared so it is never forwarded to a remote
    #: OCR provider, which reads the scan itself and would reject the field.
    page_images: PageImagesRequest | None = None

    @field_validator("pages")
    @classmethod
    def _valid_pages(cls, value: list[int] | str | None) -> list[int] | str | None:
        if isinstance(value, str):
            _page_range_count(value)  # raises ValueError on a malformed range
        return value

    def page_count(self) -> int | None:
        """How many pages this selection reserves. ``None`` for "no selection".

        The reservation floor: what admission can prove before the call is the
        caller's own page selection, list or range, or nothing at all. A
        malformed range never reaches here — ``_valid_pages`` above refuses it
        at validation, before a request row is even opened.
        """
        if self.pages is None:
            return None
        if isinstance(self.pages, str):
            return _page_range_count(self.pages)
        return len(self.pages) or None

    def upstream_payload(self, *, upstream_model: str) -> dict[str, Any]:
        payload = self.model_dump(exclude_unset=True)
        payload.pop("page_images", None)
        payload["model"] = upstream_model
        return payload


class SearchRequest(BaseModel):
    """``POST /v1/search`` — one search, through the backend the caller's group chose.

    **The one ``/v1`` request model that forbids unknown fields.** Every other
    one allows them, because every other one *forwards* the body it was given
    and a gateway that validated a counterparty's whole option set would refuse
    valid requests each time the counterparty added a field. Nothing is
    forwarded here: the body is rebuilt in the backend's own shape by its
    plugin, because Linkup wants ``q``/``depth`` and Exa wants
    ``query``/``numResults`` and no passthrough can be both. An unrecognised
    field would therefore be *dropped*, silently, and a caller who asked for a
    date range and did not get one deserves a refusal rather than results they
    will trust. (A 400, not FastAPI's 422: this app rewrites validation errors
    into the OpenAI error shape every ``/v1`` client parses.)

    There is no ``depth``, ``type`` or ``tier`` field, and that is the design.
    Which backend runs is the billing group's policy
    (``groups.search_model_id``) unless the caller names one with the optional
    ``backend`` (a model name it is granted — an ungranted name is a 404, never
    a fallback). The backend always runs at the
    vendor's default depth: the ledger records no tier because none was asked
    for, and a ceiling counted in requests bounds volume, not spend. A caller
    that needs a dearer tier names the backend directly on the passthrough.

    This revisits ADR 0071's refusal to translate, narrowly and for a reason
    that did not exist then: a group's choice is unenforceable while the vendor
    dialect lives in the caller. The translation surface is three fields in
    and three fields out, and anything fancier stays on the passthrough.
    """

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    query: str = Field(min_length=1, max_length=2000)
    #: A search backend by model name, among those the caller is granted.
    #: Absent means the billing group's policy decides. ``model`` is the
    #: name ADR 0136 gives the field, for symmetry with every other ``/v1``
    #: request; ``backend`` is the original spelling and keeps working. Sending
    #: both with different values is a 400.
    model: str | None = Field(default=None, min_length=1, max_length=200)
    backend: str | None = Field(default=None, min_length=1, max_length=200)
    #: Ask for page text per result. Costs extra on some vendors (Exa), so the
    #: ledger tier ``text`` records it. Off by default.
    include_text: bool = False
    #: A window back from now: a word, the same for every vendor.
    freshness: Literal["day", "week", "month", "year"] | None = None
    #: A language, as a BCP 47 tag. Few backends take one; those that do not
    #: answer a warning, never a different language silently.
    language: str | None = Field(default=None, min_length=2, max_length=35)
    include_domains: list[str] = Field(default_factory=list, max_length=20)
    exclude_domains: list[str] = Field(default_factory=list, max_length=20)
    #: Fields only one backend understands (Eden's ``engine``, Exa's
    #: ``category``). Unrecognised keys come back as warnings.
    vendor: dict[str, Any] = Field(default_factory=dict, max_length=10)

    @model_validator(mode="after")
    def _one_backend_name(self) -> SearchRequest:
        if self.model and self.backend and self.model != self.backend:
            raise ValueError("send the backend as `model`; `backend` is its old spelling")
        return self

    @property
    def backend_name(self) -> str | None:
        """The backend the caller named, under whichever spelling."""
        return self.model or self.backend

    #: How many results to ask for. Ten is the most a rendered answer can use,
    #: and Exa's per-result charge above ten is invisible to this ledger — a
    #: bound here rather than none because the number multiplies a vendor's
    #: bill in a way no row here can see.
    max_results: int = Field(default=5, ge=1, le=10)


class SearchResultItem(BaseModel):
    """One result of ``POST /v1/search``, in the gateway's own shape.

    Title, URL and snippet are the intersection every backend can supply:
    Linkup answers ``name``/``url``/``content``, Exa answers
    ``title``/``url``/``summary``, Jina answers ``title``/``url``/``description``,
    DuckDuckGo answers ``result__a``/``result__snippet`` HTML.
    Anything richer — scores, dates, favicons — stays on the passthrough,
    where the vendor's own shape survives verbatim.
    """

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    title: str
    url: str
    snippet: str = ""
    #: Absent, not empty, when the backend did not supply them (ADR 0136).
    text: str | None = None
    published_at: str | None = None
    score: float | None = None


class SearchResponse(BaseModel):
    """The unified answer: normalised results, and which backend ran.

    ``backend`` names the plugin that ran (``linkup``, ``exa``, ``jina``,
    ``duckduckgo``), not the model row: it is what the ledger's
    ``own_search_backend`` column carries, and a single search never mixes
    backends, so one name is the whole story.
    """

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    results: list[SearchResultItem] = Field(default_factory=list)
    backend: str
    #: The model row (the backend as the caller names it), as ADR 0136 puts it.
    model: str = ""
    usage: dict[str, int] = Field(default_factory=lambda: {"requests": 1})
    #: Every option the backend ignored or approximated; empty when none.
    warnings: list[str] = Field(default_factory=list)
    #: What the vendor said about how it served the search (engine, its own
    #: reported cost). Informational, never billed from.
    vendor: dict[str, Any] | None = None


class ImageGenerationRequest(BaseModel):
    """``POST /v1/images/generations``.

    ``n`` is validated here rather than left to the provider because it
    multiplies the bill: a per-image-priced model charges ``n`` times, and the
    reservation has to know the number before the request is made.
    """

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    model: str
    prompt: str
    n: int = Field(default=1, ge=1, le=10)
    size: str | None = None
    response_format: str | None = None

    def upstream_payload(
        self, outcome: RedactionOutcomeLike, *, upstream_model: str
    ) -> dict[str, Any]:
        payload = self.model_dump(exclude_unset=True)
        payload["model"] = upstream_model
        first = outcome.messages[0] if outcome.messages else {}
        payload["prompt"] = str(first.get("content") or "")
        return payload


class SpeechRequest(BaseModel):
    """``POST /v1/audio/speech``: the OpenAI-compatible speech shape.

    Only the declared fields are forwarded. An undeclared one may carry text
    that no privacy rule has screened, so it is ignored. ``extra="allow"`` is
    there only so the route can refuse ``stream`` by name and read the session
    identifiers that routing uses.
    """

    model_config = ConfigDict(extra="allow", protected_namespaces=())

    model: str
    input: str
    #: Style directions in words (OpenAI's ``instructions``): text, so screened
    #: and counted with ``input``.
    instructions: str | None = None
    #: Not sent when absent, so the provider's own default applies.
    voice: str | None = None
    speed: float = Field(default=1.0, ge=0.25, le=4.0)
    response_format: Literal["mp3", "wav", "opus", "flac", "aac", "pcm"] = "mp3"

    def screened_messages(self) -> list[dict[str, Any]]:
        """The caller's text as the redactor reads it: ``input``, then ``instructions``."""
        texts = [self.input]
        if self.instructions:
            texts.append(self.instructions)
        return [{"role": "user", "content": text} for text in texts]

    def upstream_payload(
        self, outcome: RedactionOutcomeLike, *, upstream_model: str
    ) -> dict[str, Any]:
        texts = [str(message.get("content") or "") for message in outcome.messages]
        payload: dict[str, Any] = {
            "model": upstream_model,
            "input": texts[0] if texts else "",
            "speed": self.speed,
            "response_format": self.response_format,
        }
        if self.instructions:
            payload["instructions"] = texts[1] if len(texts) > 1 else ""
        if self.voice is not None:
            payload["voice"] = self.voice
        return payload


class SpeechModelChoice(ResponseModel):
    """A speech model the console's Speech screen may offer."""

    id: str
    display_name: str | None = None


class SpeechModelChoices(ResponseModel):
    data: list[SpeechModelChoice]


class OcrCapability(ResponseModel):
    """What ``POST /v1/ocr`` does with one OCR model.

    Present on an OCR model's card, null on every other kind, and absent on an
    older gateway: a client reads the card instead of sending ``pages`` and
    learning from a 400.
    """

    #: Whether the model honours ``pages`` (a list or an inclusive range). When
    #: false the request is refused with 400 ``pages_not_supported``: ask for the
    #: whole document once and keep the pages.
    page_selection: bool = True


class SearchCapability(ResponseModel):
    """What ``POST /v1/search`` does with one search backend (ADR 0136).

    Present on a search backend's card, absent on an older gateway: a client
    reads the card instead of probing the route for a 400.
    """

    unified: bool = True
    #: True on the one backend the caller's billing group searches with when a
    #: request names none. False everywhere else and for anonymous callers.
    default: bool = False
    #: The unified options the backend acts on; the others are accepted and
    #: answered as warnings.
    options: list[str] = Field(default_factory=list)
    #: The ``vendor`` keys the backend reads.
    vendor_fields: list[str] = Field(default_factory=list)


class ModelCard(ResponseModel):
    """One entry of ``GET /v1/models``, in OpenAI's shape."""

    id: str
    object: Literal["model"] = "model"
    created: int
    owned_by: str = "gateway"
    # Non-standard but useful additions; OpenAI clients ignore unknown fields.
    context_window: int | None = None
    max_output_tokens: int | None = None
    # The "in" half. Distinct from ``context_window`` because a provider can
    # cap prompt harder than the window total implies; null means unknown.
    max_input_tokens: int | None = None
    # The effort the gateway applies when a chat request names none, so a client
    # may show it as the starting choice. Null when the model has no default.
    default_reasoning_effort: str | None = None
    # The efforts the model accepts, as its operator declared them; null when
    # nobody has (a client then offers its usual levels). See the model column.
    reasoning_efforts: list[str] | None = None
    display_name: str | None = None
    # The alias's or the model's own free text (ADR 0101). Null when nobody has
    # written one, which is the common case and a normal answer here: Cerea has
    # parsed a null `display_name` since 0.15.6, and a name the operator never
    # gave has no honest value to put in this field.
    description: str | None = None
    # What the model accepts, produces and can do. Not in OpenAI's schema
    # either, and the reason a client can pick a model that does tool calling
    # without a lookup table of its own (ADR 0031).
    input_modalities: list[str] = Field(default_factory=list)
    output_modalities: list[str] = Field(default_factory=list)
    supported_features: list[str] = Field(default_factory=list)
    # Which of this gateway's routes will serve it. Not in OpenAI's schema,
    # where the listing is per-endpoint and the question does not arise — here
    # one listing covers chat, embedding and image models, and without this a
    # client has to guess and get a 400 to find out (ADR 0030).
    kind: str = "chat"
    # For a decision model: the request forms it accepts, each served by
    # translation when the provider speaks the other dialect. Empty otherwise.
    decision_forms: list[str] = Field(default_factory=list)
    # An OCR model only: what the OCR route does with it (``page_selection``).
    # Null on every other kind.
    ocr: OcrCapability | None = None
    #: A search backend only (``?include=search``): how the unified search route
    #: treats it. Null on every other kind.
    search: SearchCapability | None = None
    # True for a model behind a provider of kind `internal` — this deployment's
    # own extractor is the case today. Never true in the default listing, which
    # hides every internal-provider model outright; appears only on the ones
    # `?include=ocr` chooses to show anyway. A caller building a picker needs
    # this to tell "runs on this server, nothing leaves it" apart from an
    # ordinary catalogue entry.
    local: bool = False
    # True for the caller's own (bring-your-own-key) model, whose `id` is then
    # `my/<name>`. Never true for another caller's: a private model is listed
    # to its owner only. Read with `.nullish()` by older clients.
    byok: bool = False
    # Whether every signed-in user may use this name (ADR 0045), so a client can
    # offer an administrator only models all their users can use. An alias says
    # its own flag, never the target's: access is decided on the name sent (ADR
    # 0101). Always false for a private (`my/...`) model.
    is_public: bool = False


class ModelList(ResponseModel):
    object: Literal["list"] = "list"
    data: list[ModelCard] = Field(default_factory=list)


# -- management API ---------------------------------------------------------


class GroupSummary(ResponseModel):
    id: uuid.UUID
    name: str
    description: str | None = None


class MeResponse(ResponseModel):
    id: uuid.UUID
    email: str | None
    display_name: str | None
    is_admin: bool
    groups: list[GroupSummary]
    default_billing_group: GroupSummary | None
    # Who owns this identity: "local" means a password here is the way in, and
    # the console can offer password management; anything else is the IdP's
    # (ADR 0049). `has_password` distinguishes a local account with a password
    # from one without — the set of states ADR 0043 made three.
    issuer: str
    has_password: bool = False
    #: ADR 0096: which capabilities this person holds. The console's key page
    #: reads `api_keys` to decide whether to offer minting.
    capabilities: CapabilityFlags | None = None
    #: `GATEWAY_CHAT__ENABLED`: the console shows the chat-only capabilities
    #: (code agents, local connectors) only when true.
    chat_enabled: bool = False
    #: `GATEWAY_SHOW_API_KEYS`: new keys can be shown again to their owner.
    api_keys_can_be_shown: bool = False
    #: `GATEWAY_CHAT__URL`: where members open the chat, for the console's link
    #: back to it. Empty when the deployment does not say.
    chat_url: str = ""
    #: The caller's login in the bundled Authelia, when they have one under the
    #: active provider: the console offers "Change password" only then. Same
    #: meaning as on the admin users listing.
    bundled_login: str | None = None


class ChangePasswordRequest(BaseModel):
    """Lengths are checked by the route, which words the refusal itself."""

    current_password: SecretStr
    new_password: SecretStr
    #: Also end the user's other browser sessions, the chat's and their machines'.
    sign_out_others: bool = False


class CapabilityFlags(ResponseModel):
    """The two ADR 0096 capabilities, as one person effectively holds them.

    ``code_agents``: the /code panel and the machine links that serve it.
    ``api_keys``: minting and using ``gwk_`` keys. Computed from the folded
    deployment setting and the person's memberships — see
    ``gateway.capabilities``.
    """

    #: Null (not reported) when the gateway has no chat
    #: (`GATEWAY_CHAT__ENABLED` false): code agents and local connectors are
    #: chat concepts, and a false there would read as a refusal.
    code_agents: bool | None = None
    api_keys: bool
    #: Local MCP connectors (ADR 0102): a connectors-only machine.
    local_connectors: bool | None = None
    #: Bring your own key: the person may add their own providers and models
    #: and use them privately (`/api/me/providers`, `/api/me/models`). Reported
    #: with or without a chat.
    byok: bool = False
    #: Console access: the person may use the gateway's web console. Chat-only
    #: members (false) manage nothing here and read their quotas in the chat.
    #: `byok` is reported false whenever this is, since BYOK is managed in the
    #: console. Defaults to true, so an older client's absence reads as allowed.
    console: bool = True


class CallerIdentity(ResponseModel):
    """What ``GET /v1/me`` answers, deliberately beside :class:`MeResponse`.

    The two answer the same question through different doors, and keeping them
    in one file is what makes the differences visible instead of accidental.
    ``MeResponse`` is behind a session cookie and talks to the console, so it
    carries what a console screen needs — the issuer, whether a password
    exists, group ids for the pickers. This one is behind a ``/v1`` credential
    and talks to programs, so it carries names: a client that has only ever
    seen ``x-bill-to`` and ``/v1/billing/groups`` has never needed a group id.

    ``is_admin`` is the one field that is not the same fact in both. See
    ``routers/identity.py``: here it answers for the *credential*, which is why
    ``credential`` is beside it rather than left to be inferred.
    """

    object: str = "user"
    id: uuid.UUID
    email: str | None
    display_name: str | None
    is_admin: bool
    #: Which kind of credential authenticated this call, because ``is_admin``
    #: is false for every API key and a client must be able to tell that from
    #: "this person is not an administrator".
    credential: Literal["access_token", "api_key"]
    #: Effective membership names — what the person holds here, not what a
    #: token claims (ADR 0057).
    groups: list[str]
    default_billing_group: str | None
    #: What *this* caller's requests bill right now, which is not always the
    #: default: a key may pin a group, and a bearer request may name one.
    #: Null for a caller with no usable group at all (ADR 0093 to-do item 2)
    #: — this route authenticates but never requires one, unlike every
    #: metered ``/v1`` route, which still refuses that caller outright.
    billing_group: str | None
    #: A session the chat opened before this instant is no longer good: the
    #: account was disabled, merged into, or recovered (ADR 0093). Null when
    #: nothing has ever revoked this person's sessions.
    sessions_valid_after: datetime | None = None
    #: The newest time another account was merged into this one. A chat that
    #: has not folded its records since then asks `/v1/me/identities`.
    merged_at: datetime | None = None
    #: ADR 0096: which capabilities this person holds. Absent (an older
    #: gateway without the field) means *allowed* — the chat must treat a
    #: missing answer as permission, never as a refusal, so an upgrade never
    #: locks a chat-only person out of a surface they had.
    capabilities: CapabilityFlags | None = None


class IdentityRef(ResponseModel):
    """One ``(issuer, subject)`` that signs in as a gateway user (ADR 0093)."""

    issuer: str
    subject: str


class MeIdentities(ResponseModel):
    """``GET /v1/me/identities``: everything that names this person here.

    The chat keys its own records on the gateway's ``id`` and uses the rest to
    adopt records it has not keyed yet (``identities``) and to fold records of
    accounts merged into this one (``merged_from``, chains resolved).
    """

    id: uuid.UUID
    identities: list[IdentityRef]
    merged_from: list[uuid.UUID]


class SessionAnnounce(MeIdentities):
    """``POST /v1/session/announce``: the chat's sign-in door (ADR 0093).

    Called by the chat's login callback with the fresh access token (``azp``
    must be the chat client). The gateway fetches userinfo itself and runs
    the same sign-in sequence as the console callback — links, bindings,
    admin rules, bootstrap — then answers who this is. A disabled account
    answers 403, never this body.
    """

    is_active: bool
    is_admin: bool
    sessions_valid_after: datetime | None = None
    merged_at: datetime | None = None


class SetDefaultBillingGroupRequest(BaseModel):
    group_id: uuid.UUID


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(default="", max_length=255)
    # None means "resolve against the user's default billing group at request
    # time", so the key follows the user's later changes.
    billing_group_id: uuid.UUID | None = None
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class ApiKeyResponse(ResponseModel):
    id: uuid.UUID
    name: str
    prefix: str
    billing_group: GroupSummary | None
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    #: A stored copy exists and the key still works, so
    #: `POST /api/me/keys/{id}/show` can return it after a fresh sign-in.
    can_be_shown: bool = False


class ApiKeyCreatedResponse(ApiKeyResponse):
    """Includes the secret. Never returned again, except by
    `POST /api/me/keys/{id}/show` with `GATEWAY_SHOW_API_KEYS` on."""

    secret: str


class ApiKeySecretResponse(ResponseModel):
    secret: str


class UsageSummaryResponse(ResponseModel):
    window_seconds: int
    requests: int
    total_tokens: int
    cost: Money
    currency: str
    # Split so a reader can tell measured spend from inferred spend.
    estimated_requests: int = 0


class CallerUsageResponse(UsageSummaryResponse):
    """A caller's own spend: what their quotas and groups see, and their own keys.

    The inherited figures are usage on the deployment's providers, unchanged in
    meaning. ``own_keys`` is usage on the caller's **own** providers and keys
    (bring your own key): recorded for their information, priced at their own
    price rows (unpriced models have no cost), and counted by no quota except the
    ones the caller put on their own provider or model, nor by any group or
    administrator report.
    """

    own_keys: UsageSummaryResponse


class LimitRuleResponse(ResponseModel):
    id: uuid.UUID
    name: str
    scope: str
    scope_id: uuid.UUID | None
    metric: str
    # Exactly one of these is set: a rolling window in seconds, or a calendar
    # period that resets on its own boundary (ADR 0025).
    window_seconds: int | None = None
    period: str | None = None
    # "3600s" or "month" — one string a UI can print without branching.
    window_label: str = ""
    limit_value: Money
    #: "aggregate", "each_member" (ADR 0098) or "each_user": whose budget this rule is.
    applies_to: str = "aggregate"
    #: A user rule that replaces the global each-user ceiling for that person.
    overrides_each_user: bool = False
    #: Set by the user on themselves or on one of their keys (ADR 0148).
    self_imposed: bool = False
    #: Optional filter: the rule counts only requests served by this provider
    #: and/or this model (the model that *served*, so an alias's target). Null
    #: for a rule on all usage. The names are for display.
    provider_id: uuid.UUID | None = None
    provider_name: str | None = None
    model_id: uuid.UUID | None = None
    model_name: str | None = None
    is_active: bool
    #: What the counter holds: spent plus ``reserved``.
    current_value: Money | None = None
    #: The part of ``current_value`` that requests still running have reserved
    #: and not yet spent (worst-case or estimated, replaced by the real cost
    #: when each finishes). Null when it cannot be told.
    reserved: Money | None = None
    # Null unless the rule has ever been reset. Consumption before this instant
    # does not count towards the limit; it is still in the billing report.
    last_reset_at: datetime | None = None


class QuotaWindowHealth(ResponseModel):
    """One rule's current window, counter against ledger (``GET /quota/health``)."""

    rule_id: uuid.UUID
    rule_name: str
    scope: str
    scope_id: uuid.UUID | None
    metric: str
    window_label: str
    is_active: bool
    #: Set on rows of a per-member (ADR 0098) or per-user rule: whose budget this is.
    member_id: uuid.UUID | None = None
    # What the counter key is called for this window ("g3600", "p2026-10"), so an
    # operator can find it in Valkey. The key itself is not returned.
    window_id: str
    # Null when the counter store could not be read: unknown, not zero.
    counter_value: Money | None
    ledger_total: Money
    #: What requests still running hold in the counter and the ledger cannot
    #: see yet (summed from their rows). Not drift.
    reserved: Money | None = None
    # counter - ledger - reserved: the drift left once running requests are
    # accounted for. Positive means over-counted, which refuses early.
    difference: Money | None
    counter_ttl_seconds: int | None
    # Rows in this window still in_progress after 30 minutes: excluded from
    # the ledger total, and the first suspect when the two disagree.
    stale_in_progress: int


class QuotaHealthResponse(ResponseModel):
    windows: list[QuotaWindowHealth]
    # The short-lived election key one worker holds while rebuilding a cold
    # cache. Absent in normal running; there is no longer a permanent marker.
    rebuild_lock_present: bool
    rebuild_lock_ttl_seconds: int | None


class QuotaReconcileEntry(ResponseModel):
    rule_id: uuid.UUID
    rule_name: str
    window_id: str
    before: Money
    after: Money
    #: Set on windows of a per-member (ADR 0098) or per-user rule: whose budget moved.
    member_id: uuid.UUID | None = None


class QuotaReconcileResponse(ResponseModel):
    reconciled: list[QuotaReconcileEntry]
    corrected: int


class MyLimitResponse(ResponseModel):
    """One quota rule that constrains the caller, and how much of it is spent.

    Deliberately narrower than :class:`LimitRuleResponse`. It carries no
    ``scope_id`` — the only scopes here are global, this user, or a group they
    are in, so an id would name either themselves or something they already know
    — and no ``is_active``, because an inactive rule is not returned at all.

    ``current_value`` is absent, not zero, when the counter store cannot be
    reached. A budget shown as untouched because Valkey is down is worse than one
    shown as unknown.
    """

    id: uuid.UUID
    name: str
    #: "global", "group" or "user" — enough to say whose ceiling this is.
    scope: str
    #: "aggregate", "each_member" (ADR 0098) or "each_user": a per-member or
    #: per-user rule answers for the caller's own share, an aggregate rule for
    #: the scope's total. Additive,
    #: so existing consumers keep parsing.
    applies_to: str = "aggregate"
    #: True on a rule that stands in for the global each-user ceiling for this
    #: caller (the ceiling shown here is then their real one).
    overrides_each_user: bool = False
    #: Set by the user on themselves (ADR 0148): the rules this user may change.
    self_imposed: bool = False
    #: Set when the rule limits one provider or model only; it then counts, and
    #: refuses, only requests that provider or model serves.
    provider_name: str | None = None
    model_name: str | None = None
    metric: str
    window_label: str = ""
    limit_value: Money
    #: What the counter holds: spent plus ``reserved``.
    current_value: Money | None = None
    #: The part of ``current_value`` that the caller's requests still running
    #: have reserved and not yet spent. Null when it cannot be told; an older
    #: client that does not read it sees the same ``current_value`` as before.
    reserved: Money | None = None
    #: The caller's own notification thresholds on this rule (ADR 0052).
    notification_thresholds: list[int] = Field(default_factory=list)


class PystinoUsageResponse(ResponseModel):
    """``GET /v1/pystino/usage`` (ADR 0074): a bearer caller's own quotas and spend.

    The gateway's own shape under a clearly-custom path, not a mimicry of
    OpenAI's usage endpoints — the ``/v1`` usage surface was deferred
    specifically because *that* shape does not fit five-scope, cost-and-token
    quotas, and this does not reopen that question. It exists because
    ``/api/me/limits``, ``/api/me/usage`` and ``/api/me/usage/groups`` are
    behind a session cookie: unreachable from a cross-origin client and from
    any bearer-only program. One document rather than three round trips, built
    from the exact same models those routes return — a client already parsing
    the console's numbers parses this without a second shape to learn.
    """

    limits: list[MyLimitResponse]
    usage: CallerUsageResponse
    #: Per-group spend, keyed by group name — as `/api/me/usage/groups` keys it.
    groups: dict[str, UsageSummaryResponse]


class TagUsageRow(ResponseModel):
    """One label's total: what the gateway metered for the caller's tagged requests."""

    tag: str
    requests: int
    prompt_tokens: int
    completion_tokens: int
    cached_prompt_tokens: int
    cost: Money
    currency: str
    first_at: datetime
    last_at: datetime


class TagUsageResponse(ResponseModel):
    """``GET /v1/pystino/usage/tags``: one row per asked-for tag that has usage."""

    tags: list[TagUsageRow]


class MyNotificationThresholdsRequest(BaseModel):
    """Replace the caller's thresholds for one rule. Percentages 1-100."""

    thresholds: list[int] = Field(default_factory=list)


# -- administration ---------------------------------------------------------
#
# Deliberately explicit rather than reusing the ORM: an admin API that accepts
# whatever fields happen to exist on a model is how someone eventually PATCHes a
# primary key.


class CatalogueOriginResponse(ResponseModel):
    """Where one catalogue field's current value came from."""

    field: str
    #: ``builtin`` (shipped in the image), ``override`` (the operator directory),
    #: or ``console`` (managed in the admin console).
    layer: Literal["builtin", "override", "console"]
    #: The file inside that layer.
    file: str


class CatalogueRetentionResponse(ResponseModel):
    """What the provider keeps. ``null`` is *unknown*, never "no"."""

    #: ``published`` / ``various`` (a router) / ``not_published``; null only on
    #: an operator-added entry that never says.
    status: Literal["published", "various", "not_published"] | None = None
    zero_data_retention: bool | None = None
    zero_data_retention_available: bool | None = None
    retention_days: int | None = None
    trains_on_customer_data: bool | None = None
    note: str | None = None
    source_url: str | None = None


class CatalogueSourceResponse(ResponseModel):
    """A primary source a fact was read from, and the day it was read."""

    url: str
    retrieved: date
    covers: str | None = None


class CataloguePriceHintResponse(ResponseModel):
    model: str
    effective_from: date
    currency: str
    input_per_mtok: Decimal | None = None
    output_per_mtok: Decimal | None = None
    cache_read_per_mtok: Decimal | None = None
    cache_write_per_mtok: Decimal | None = None
    per_image: Decimal | None = None
    per_page: Decimal | None = None
    per_minute: Decimal | None = None
    per_mchar: Decimal | None = None


class CatalogueModelListResponse(ResponseModel):
    currency: str | None = None
    price_per: Literal["million_tokens", "token"] | None = None
    fields: dict[str, str] = Field(default_factory=dict)
    inputs: dict[str, str] = Field(default_factory=dict)
    features: dict[str, str] = Field(default_factory=dict)


class CatalogueModelFactsResponse(ResponseModel):
    kind: str | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_modalities: list[str] | None = None
    features: list[str] | None = None
    reasoning_efforts: list[str] | None = None


class CatalogueEntryResponse(ResponseModel):
    """One entry of the provider catalogue, with where each field came from."""

    id: str
    name: str
    description: str | None = None
    plugin: str
    #: The entry's URL, else the plugin's own default; null when neither exists.
    base_url: str | None = None
    #: A sample address for a self-hosted type with no endpoint of its own.
    base_url_example: str | None = None
    #: Per-vendor notes (the server flags tools and reasoning need).
    notes: list[str] = Field(default_factory=list)
    prefix: str = ""
    region: str | None = None
    region_note: str | None = None
    retention: CatalogueRetentionResponse
    sources: list[CatalogueSourceResponse] = Field(default_factory=list)
    price_hints: list[CataloguePriceHintResponse] = Field(default_factory=list)
    origins: list[CatalogueOriginResponse] = Field(default_factory=list)
    model_list: CatalogueModelListResponse | None = None
    models: dict[str, CatalogueModelFactsResponse] = Field(default_factory=dict)
    price_file_tag: str | None = None
    models_dev_tag: str | None = None
    thinking_field: Literal["reasoning_content", "reasoning", "reasoning_text"] | None = None
    #: True when a console DB row exists for this entry (custom entry or override).
    has_console_override: bool = False
    #: True when this id exists in built-in or operator YAML files.
    has_base_layer: bool = False


class LinkedProviderSummary(ResponseModel):
    id: uuid.UUID
    name: str


class CatalogueEntryDetailResponse(ResponseModel):
    entry: CatalogueEntryResponse
    #: Raw DB patch dict (excluding `id`), or null when not overridden in console.
    console_patch: dict[str, Any] | None = None
    #: YAML representation of the console patch (or full merged entry if no console row).
    yaml: str
    linked_provider_count: int = 0
    linked_providers: list[LinkedProviderSummary] = Field(default_factory=list)


class CatalogueStatusResponse(ResponseModel):
    sources: list[str] = Field(default_factory=list)
    entry_count: int = 0
    console_count: int = 0
    file_reload_error: str | None = None
    bad_rows: list[str] = Field(default_factory=list)


class CatalogueEntryWriteRequest(BaseModel):
    """Create or update one console catalogue entry, via structured fields or YAML.

    Give exactly one of ``entry`` (a dict matching ``EntryPatch``) or ``yaml``
    (a single-entry YAML snippet).
    """

    entry: dict[str, Any] | None = None
    yaml: str | None = Field(default=None, max_length=262_144)


class CatalogueValidateRequest(BaseModel):
    """Dry-run validation of a structured entry or YAML document."""

    entry: dict[str, Any] | None = None
    yaml: str | None = Field(default=None, max_length=262_144)


class CatalogueValidateResponse(ResponseModel):
    valid: bool
    errors: list[str] = Field(default_factory=list)
    entries: list[CatalogueEntryResponse] = Field(default_factory=list)
    normalized_yaml: str | None = None
    #: Raw validated patch dicts (excluding ``id``) in the same order as ``entries``.
    patches: list[dict[str, Any]] = Field(default_factory=list)


class CatalogueYamlImportRequest(BaseModel):
    yaml: str = Field(min_length=1, max_length=262_144)
    overwrite: bool = False


class CatalogueImportResponse(ResponseModel):
    created: list[str] = Field(default_factory=list)
    updated: list[str] = Field(default_factory=list)
    entries: list[CatalogueEntryResponse] = Field(default_factory=list)


class CatalogueDeleteResponse(ResponseModel):
    deleted_id: str
    reverted_to_base: bool
    entry: CatalogueEntryResponse | None = None
    affected_providers: int = 0


class ProviderResponse(ResponseModel):
    """A provider, minus its credential.

    The API key is never returned — only ``api_key_hint``, which is enough to
    tell two keys apart and useless to whoever reads it (ADR 0027).
    """

    id: uuid.UUID
    name: str
    description: str | None
    base_url: str
    api_key_hint: str
    has_api_key: bool
    extra_headers: dict[str, str]
    is_active: bool
    plugin: str | None = None
    kind: str = "provider"
    billing_mode: str = "own_prices"
    #: Prepended to every model name this provider contributes, so two vendors
    #: whose tiers share a word do not collide. Empty means none.
    prefix: str = ""
    #: The catalogue entry this row is an instance of, if any (backlog P4).
    catalogue_id: str | None = None
    #: That entry as the gateway holds it now, with the origin of every field.
    #: Null when the row is not linked, or when the entry is gone (see below).
    catalogue: CatalogueEntryResponse | None = None
    #: True when ``catalogue_id`` names an entry this catalogue no longer has: the
    #: row keeps working, and its region and retention are unknown.
    catalogue_missing: bool = False
    #: Active models behind this provider with no price row. Reported because a
    #: provider in `provider_reported` billing mode still needs prices: admission
    #: happens *before* the request and the counterparty's figure only exists
    #: after, so an unpriced model reserves nothing and has no cost ceiling at
    #: all. Worth a warning on the console rather than an overspend.
    unpriced_model_count: int = 0
    #: What the named plugin actually is, so the console can show that a router
    #: is configured as one rather than only that somebody typed the word.
    plugin_kind: str | None = None
    #: When the provider's upstream began refusing for lack of credit, or null.
    #: The console shows an "Out of credit" badge with it, on the provider and on
    #: its models; it clears itself with the next successful request.
    out_of_credit_at: datetime | None = None
    model_count: int
    created_at: datetime
    updated_at: datetime


def _known_plugin(value: str | None) -> str | None:
    """Refuse a plugin name the registry does not know.

    At the boundary, because the alternative is discovering it at request time —
    and the recorder's fallback there is the generic reader, which reports no
    cost and no serving endpoint. A router accepted by name and silently read as
    a plain provider looks like a working deployment that has stopped recording
    where its money went.
    """
    if value is None or value == "":
        return None
    normalised = value.strip().lower()
    if normalised not in plugin_registry.available():
        raise ValueError(
            f"unknown provider plugin {value!r}; installed: "
            f"{', '.join(plugin_registry.available())}"
        )
    return normalised


#: Empty string clears it, back to the generic OpenAI-compatible behaviour.
PluginName = Annotated[str | None, AfterValidator(_known_plugin)]


class ProviderCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    description: str | None = None
    # Optional because a plugin may know it: choosing the Cortecs type is the
    # act of choosing its endpoint, and an operator re-typing a URL the plugin
    # already knows is a typo with extra steps. Refused at the route when the
    # named plugin has no default to fall back to.
    base_url: str | None = Field(default=None, min_length=1, max_length=500)
    # Write-only. Optional because a local vLLM or Ollama needs no credential.
    api_key: SecretStr | None = None
    extra_headers: dict[str, str] = Field(default_factory=dict)
    is_active: bool = True
    # Which plugin carries this counterparty's quirks, and what kind it is
    # (ADR 0032). Null plugin is the generic OpenAI-compatible behaviour. It
    # replaced `auth_scheme`, `forward_stream_options` and `upstream_cost_unit`,
    # each of which was a column added for one counterparty's habit.
    plugin: PluginName = None
    kind: Literal["provider", "router", "search"] = "provider"
    # Prepended to every model name this provider contributes, so two vendors
    # whose tiers share a word ("deep", "fast") do not collide. Optional:
    # empty is the honest default, and a prefix is a judgement about a
    # catalogue the operator can already see.
    prefix: str = Field(default="", max_length=32, pattern=r"^[a-zA-Z0-9._-]*$")
    # Whose figure is the charge (ADR 0032 decision 6). Validated against the
    # named plugin below: pass-through needs a plugin that asserts its figure is
    # the counterparty's actual charge.
    billing_mode: Literal["own_prices", "provider_reported"] = "own_prices"
    # The catalogue entry this provider is an instance of (backlog P4). When
    # given, what the request leaves out (plugin, endpoint, prefix) is taken from
    # the entry; what the request states always wins.
    catalogue_id: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _billing_mode_needs_a_plugin_that_can_claim_it(self) -> ProviderCreateRequest:
        _check_billing_mode(self.plugin, self.billing_mode)
        return self


class ProviderUpdateRequest(BaseModel):
    """Every field optional; only what is sent is changed.

    ``api_key`` follows a three-way convention that a plain optional string
    cannot express: omitted leaves the stored key alone, a value replaces it, and
    an empty string removes it. Without the distinction there is no way to clear
    a credential without deleting the provider.
    """

    # Same rule as on create, so a rename cannot produce a name that could not
    # have been created.
    name: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$"
    )
    description: str | None = None
    base_url: str | None = Field(default=None, min_length=1, max_length=500)
    api_key: SecretStr | None = None
    extra_headers: dict[str, str] | None = None
    is_active: bool | None = None
    plugin: PluginName = None
    kind: Literal["provider", "router", "search"] | None = None
    billing_mode: Literal["own_prices", "provider_reported"] | None = None
    # Setting or changing this re-applies it to the models already here: a
    # prefix that only reached future imports would leave the catalogue
    # half-disambiguated. An empty string removes the prefix and un-names the
    # models that carry it.
    prefix: str | None = Field(default=None, max_length=32, pattern=r"^[a-zA-Z0-9._-]*$")
    # Link the row to a catalogue entry, or unlink it with an empty string. Only
    # the link changes: nothing is copied from the entry into the row.
    catalogue_id: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _billing_mode_needs_a_plugin_that_can_claim_it(self) -> ProviderUpdateRequest:
        # `plugin` may be unset on a partial update, in which case this validates
        # against the generic default and refuses — which is the safe answer: a
        # mode change and the plugin that justifies it belong in one request.
        _check_billing_mode(self.plugin, self.billing_mode)
        return self


def _check_billing_mode(plugin: str | None, mode: str | None) -> None:
    """Pass-through billing needs a plugin that asserts an authoritative figure.

    Refused here rather than discovered later: with no such assertion every
    request would take the fallback path and bill from our own prices anyway, so
    the configuration would claim one thing and do another.
    """
    if mode != "provider_reported":
        return
    try:
        resolved = plugin_registry.resolve(plugin)
    except plugin_registry.UnknownPluginError as exc:  # pragma: no cover - caught earlier
        raise ValueError(str(exc)) from exc
    if not getattr(resolved, "reports_authoritative_cost", False):
        raise ValueError(
            f"the {resolved.name!r} plugin does not assert that the cost it reads is the "
            "counterparty's actual charge. Name a plugin that does, or leave "
            "billing_mode as 'own_prices'."
        )


class SearchBackendDeleteResponse(ResponseModel):
    """What deleting a search backend took down with it.

    A search backend and its tiers are one concept on the console's search
    screen (ADR 0071), so deleting the backend cascades instead of refusing —
    and the answer names what the cascade touched, the way a *refusal* names
    what blocked it elsewhere. The console repeats the cleared groups in its
    notice: a choice that silently vanished would otherwise be discovered the
    first time a group's unified search 404s, which is the wrong moment.
    """

    #: How many model rows (the anchor and its tiers) went with the backend.
    tiers_deleted: int
    #: Names of the groups that searched with one of the deleted tiers, and
    #: are now Off.
    cleared_groups: list[str]


class PluginBaseURLOption(ResponseModel):
    """One endpoint a provider type documents: the URL and what it is.

    The label is the plugin's knowledge — which host is the EU-only one is a
    fact about the counterparty, not a sentence the console should have to
    hold — which is why the pair travels together instead of the console
    styling URLs it cannot vouch for.
    """

    url: str
    label: str


class ProviderPluginResponse(ResponseModel):
    """An installed provider type, for the console's selector.

    The plugin *is* the provider type as far as an operator is concerned: it
    decides how the counterparty is talked to and what can be believed about
    what it charged. So the console offers these rather than a free-text field.
    """

    name: str
    label: str
    description: str
    #: `provider` implies the serving endpoint; `router` chooses it per request.
    kind: str
    #: The API protocol this provider speaks, which is its type: `openai`
    #: (OpenAI-compatible, whatever the counterparty's quirks) or `anthropic`.
    protocol: Literal["openai", "anthropic"] = "openai"
    #: The billing modes this plugin can actually support. Pass-through appears
    #: only where the plugin asserts its reported figure is the real charge, so
    #: the UI cannot offer a configuration the API would refuse.
    billing_modes: list[str]
    #: What a new provider of this type starts on.
    default_billing_mode: str = "own_prices"
    #: Whether this type accepts a catalogue ``model_list`` mapping.
    reads_generic_list: bool = False
    #: Whether this type accepts a catalogue ``thinking_field`` setting.
    takes_thinking_field: bool = False
    #: The counterparty's public endpoint, when its plugin knows one — the
    #: console pre-fills it, and a create that omits the URL gets it here too.
    #: Null for a type whose endpoints vary.
    default_base_url: str | None
    #: The endpoints the plugin documents, when there is more than one, so the
    #: console offers them as a choice rather than free-text URL entry — for a
    #: decision with exactly two documented values, free text is a typo waiting
    #: to happen. Empty means the default above is the whole of the answer; the
    #: API itself keeps accepting any base URL, because a hand-set one is the
    #: operator's own (a private gateway, a proxy) and stays legitimate.
    base_url_options: list[PluginBaseURLOption] = Field(default_factory=list)
    #: Whether creating a provider of this type needs a credential. False for
    #: the keyless search backend, so the console offers creation without one
    #: instead of demanding a dummy key. True for everything else, which is
    #: also what an installed third-party plugin reports by saying nothing.
    requires_api_key: bool = True
    #: A server the administrator runs (vLLM, SGLang, llama.cpp): its models
    #: import free and the console can probe it for context window and tools.
    self_hosted: bool = False
    #: Whether a `decision` model can be served through this type (ADR 0100).
    #: The console says so before an administrator makes one that would be
    #: refused.
    supports_decisions: bool = False
    #: A search backend whose models are engines to import one by one (Eden AI),
    #: so Discover from providers can list it. False for every other search
    #: backend, which has one model and no list to read.
    offers_search_models: bool = False
    #: What a provider row with no plugin named resolves to.
    is_default: bool


class ProviderTestResponse(ResponseModel):
    """The result of calling a provider's ``/models``.

    Run against the row as stored, so it exercises the credential the gateway
    would actually send rather than one the operator retypes.
    """

    ok: bool
    status_code: int | None = None
    detail: str
    model_count: int | None = None
    # A handful of ids, as evidence the response was a real catalogue.
    sample: list[str] = Field(default_factory=list)
    latency_ms: int | None = None


def _no_my_prefix(value: str | None) -> str | None:
    """``my/`` addresses a user's own (BYOK) model on /v1, so no stored name may start with it."""
    if value is not None and value.startswith("my/"):
        raise ValueError(
            "a model name cannot start with 'my/': that prefix addresses a user's own models"
        )
    return value


class ModelCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)

    _name_is_not_reserved = field_validator("name")(_no_my_prefix)
    upstream_model: str = Field(min_length=1, max_length=255)
    # Which endpoint serves it. Required: a model with no provider cannot be
    # routed, and defaulting one would guess at spending money (ADR 0027).
    provider_id: uuid.UUID
    kind: Literal[
        "chat",
        "embedding",
        "image",
        "ocr",
        "transcription",
        "speech",
        "search",
        "decision",
        "rerank",
    ] = "chat"
    display_name: str | None = Field(default=None, max_length=255)
    description: str | None = None
    context_window: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    # Set by hand: the upstream's own input cap, which no catalogue reports.
    max_input_tokens: int | None = Field(default=None, ge=1)
    default_reasoning_effort: ReasoningEffort | None = None
    reasoning_efforts: Annotated[
        list[ReasoningEffortChoice] | None, AfterValidator(_declared_efforts)
    ] = None
    input_modalities: Capabilities = Field(default_factory=list)
    output_modalities: Capabilities = Field(default_factory=list)
    supported_features: Capabilities = Field(default_factory=list)
    is_active: bool = True
    # Public access (ADR 0045): any authenticated caller, billed to their own
    # default billing group. Defaults closed — widening access is a decision,
    # not a default.
    is_public: bool = False


class ModelUpdateRequest(BaseModel):
    """Every field optional; only what is sent is changed.

    ``name`` is absent on purpose. Clients send it as ``model`` and usage rows
    denormalise it, so renaming is a migration, not an edit.
    """

    upstream_model: str | None = Field(default=None, min_length=1, max_length=255)
    # Repointing a model at another provider is allowed: it is how you migrate
    # off an endpoint without changing what callers ask for.
    provider_id: uuid.UUID | None = None
    # Editable because discovery infers it from the provider's modality tags,
    # and a mis-inferred kind takes a model off the only route that would serve
    # it. Historical usage rows record the surface they actually went through,
    # so correcting this does not make past spend unreadable (ADR 0030).
    kind: (
        Literal[
            "chat",
            "embedding",
            "image",
            "ocr",
            "transcription",
            "speech",
            "search",
            "decision",
            "rerank",
        ]
        | None
    ) = None
    display_name: str | None = Field(default=None, max_length=255)
    description: str | None = None
    context_window: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    max_input_tokens: int | None = Field(default=None, ge=1)
    default_reasoning_effort: ReasoningEffort | None = None
    reasoning_efforts: Annotated[
        list[ReasoningEffortChoice] | None, AfterValidator(_declared_efforts)
    ] = None
    # Editable, because the catalogue is a claim rather than a contract: an
    # operator who has found out that a model does not really do tool calling
    # needs somewhere to record it that discovery will not immediately undo.
    input_modalities: Capabilities | None = None
    output_modalities: Capabilities | None = None
    supported_features: Capabilities | None = None
    is_active: bool | None = None
    is_public: bool | None = None


class PriceResponse(ResponseModel):
    id: uuid.UUID
    input_per_mtok: Money
    output_per_mtok: Money
    cache_read_per_mtok: Money | None
    cache_write_per_mtok: Money | None
    per_image: Money | None
    per_image_by_size: dict[str, Money] | None = None
    per_extra_megapixel: Money | None = None
    per_page: Money | None
    per_minute: Money | None
    per_mchar: Money | None
    per_search: Money | None
    currency: str
    effective_from: datetime
    source: str


class PriceRefreshRates(ResponseModel):
    """The rates a price row carries, for the refresh preview (no id, no date)."""

    input_per_mtok: Money
    output_per_mtok: Money
    cache_read_per_mtok: Money | None = None
    cache_write_per_mtok: Money | None = None
    per_image: Money | None = None
    per_extra_megapixel: Money | None = None
    per_page: Money | None = None
    per_minute: Money | None = None
    per_mchar: Money | None = None
    currency: str


class PriceRefreshItem(ResponseModel):
    """One model in a price refresh.

    ``changed``: the provider publishes a different rate than the one in force.
    ``unchanged``: the same. ``not_listed``: the provider no longer lists the
    model (nothing is touched). ``unpriced``: it lists the model with no price.
    """

    model_id: uuid.UUID
    name: str
    upstream_model: str
    status: Literal["changed", "unchanged", "not_listed", "unpriced"]
    current: PriceRefreshRates | None = None
    new: PriceRefreshRates | None = None


class PriceRefreshResponse(ResponseModel):
    items: list[PriceRefreshItem]
    #: How many new price rows were written; always 0 for a preview.
    applied: int = 0


class PriceRefreshRequest(BaseModel):
    """Which models to refresh: those named, or every changed one when omitted."""

    model_ids: list[uuid.UUID] | None = None


class PriceCreateRequest(BaseModel):
    """A new price. Prices are append-only, so this never edits an existing row."""

    # Optional because not every kind is metered on tokens. Which of them a
    # model needs depends on its kind, which only the route knows.
    input_per_mtok: Money | None = Field(default=None, ge=0)
    output_per_mtok: Money | None = Field(default=None, ge=0)
    cache_read_per_mtok: Money | None = Field(default=None, ge=0)
    cache_write_per_mtok: Money | None = Field(default=None, ge=0)
    # Per generated image, for image models priced that way. Not per million of
    # anything, and set alongside the token rates rather than instead of them —
    # a model can be metered both ways (ADR 0030).
    per_image: Money | None = Field(default=None, ge=0)
    # Per image at a given size, for models that charge by size:
    # ``{"1024x1024": "0.04", "1792x1024": "0.08"}``. A size not listed takes
    # ``per_image``; an unknown size takes the highest rate.
    per_image_by_size: dict[str, Money] | None = None
    # Per megapixel above the first, added to ``per_image`` for each image:
    # ``per_image + max(0, W*H/1e6 - 1) * per_extra_megapixel``. A size listed in
    # ``per_image_by_size`` keeps its own rate.
    per_extra_megapixel: Money | None = Field(default=None, ge=0)
    # Per page read, for OCR models. Same shape, same reason: an OCR
    # counterparty charges by the page, and a page is not a million of
    # anything.
    per_page: Money | None = Field(default=None, ge=0)
    per_minute: Money | None = Field(default=None, ge=0)
    # Per million characters, for a speech model.
    per_mchar: Money | None = Field(default=None, ge=0)
    # Per provider-side web search (ADR 0058). Per *one* search, though every
    # provider publishes it per thousand — $10 per 1,000 is 0.01 — because the
    # ledger multiplies by a count of searches, and a rate whose unit differs
    # from the count's is how a bill comes out a thousand times wrong.
    per_search: Money | None = Field(default=None, ge=0)
    # Defaults to the gateway's billing currency; anything else is refused.
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    # Future-dated prices are allowed: that is how a change is scheduled.
    effective_from: datetime | None = None

    @field_validator("per_image_by_size")
    @classmethod
    def _sizes_are_sizes(cls, value: dict[str, Decimal] | None) -> dict[str, Decimal] | None:
        """Sizes as the providers write them (``1024x1024``, ``auto``),
        lower-cased so a lookup cannot miss on case; rates not negative.
        Empty means none, so a cleared form does not store ``{}``."""
        if not value:
            return None
        cleaned: dict[str, Decimal] = {}
        for size, rate in value.items():
            key = size.strip().lower()
            if not re.fullmatch(r"[a-z0-9_-]{1,32}", key):
                raise ValueError(f"{size!r} is not an image size (e.g. 1024x1024)")
            if rate < 0:
                raise ValueError(f"the rate for {size!r} is negative")
            cleaned[key] = rate
        return cleaned


class SearchPriceResponse(ResponseModel):
    """One row of a search backend's price history.

    ``in_force`` marks the row that prices a search made now (the newest one
    that has taken effect, for its backend and tier), so the console does not
    have to redo the effective-dating rule. A price of 0 is a real price:
    "billed out of band".
    """

    id: uuid.UUID
    backend: str
    #: Null for the backend's own price; a tier name for an override.
    tier: str | None
    per_request: Money
    currency: str
    effective_from: datetime
    source: str
    in_force: bool


class SearchPriceCreateRequest(BaseModel):
    """A new per-request price for a search backend. Append-only: it never
    edits an earlier row, and a future ``effective_from`` schedules a change."""

    # The plugin name the usage ledger records (`exa`, `linkup`), which must
    # belong to a search backend configured on this gateway.
    backend: str = Field(min_length=1, max_length=32)
    # Empty for the backend's own price. Only for a backend whose tiers are
    # priced differently, as an override of that one tier.
    tier: str | None = Field(default=None, max_length=64)
    # Per single request, whatever the result count. 0 is accepted and means
    # the operator settles the vendor cost out of band.
    per_request: Money = Field(ge=0)
    # Defaults to the gateway's billing currency.
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    effective_from: datetime | None = None


class AliasPointer(ResponseModel):
    """The minimum to link to an alias: which row, and what to call it.

    Deliberately not the whole alias response. A model page showing twenty
    pointing aliases needs their names, not each one's visibility summary.
    """

    id: uuid.UUID
    name: str
    # Whether the alias is active: an inactive alias is invisible to callers
    # whatever its target does, so "this delete will break 3 names" has to be
    # able to say "2 of the 3 were already off".
    is_active: bool = True


class ModelAdminResponse(ResponseModel):
    id: uuid.UUID
    name: str
    upstream_model: str
    provider_id: uuid.UUID
    provider_name: str
    #: The provider's out-of-credit mark, repeated per model so the catalogue can badge it.
    provider_out_of_credit_at: datetime | None = None
    provider_is_active: bool
    # What kind of counterparty the provider names. Screens that list models
    # as things a caller could pick read this to leave infrastructure out
    # (`internal`, the extractor) the way they already leave search tiers out
    # by the model's own kind.
    provider_kind: str
    #: Whether the provider is a server the administrator runs, so the model page
    #: can offer the server probe.
    provider_self_hosted: bool = False
    #: Whether the provider is another Pystino, whose model metadata the model
    #: page can re-sync (`POST /models/{id}/probe`).
    provider_syncs_metadata: bool = False
    # "chat" or "embedding": which /v1 route may use it (ADR 0028).
    kind: str
    display_name: str | None
    description: str | None
    is_active: bool
    is_public: bool
    context_window: int | None
    max_output_tokens: int | None
    max_input_tokens: int | None
    default_reasoning_effort: str | None = None
    reasoning_efforts: list[str] | None = None
    input_modalities: list[str]
    output_modalities: list[str]
    supported_features: list[str]
    created_at: datetime
    current_price: PriceResponse | None
    granted_to: list[str]
    # Users granted this model personally, over and above their groups.
    granted_to_users: list[str] = Field(default_factory=list)
    #: The aliases that resolve to **this** model (ADR 0101). On the model's
    #: page, so that deleting or deactivating it shows which names will stop
    #: working. Never populated on the listing — it is a second query per row,
    #: and a page of forty models does not need forty of them.
    aliases_pointing_here: list[AliasPointer] = Field(default_factory=list)


# -- aliases (ADR 0101) ------------------------------------------------------


class ModelKindCount(ResponseModel):
    """One kind's figures for the tabs of the Models screen."""

    total: int
    #: Models whose status is `needs_price` (see `gateway.model_status`).
    needs_price: int


class ModelAdminPage(Page[ModelAdminResponse]):
    """A page of models, plus per-kind counts over everything the filters match.

    `counts` honours `q`, `provider_id` and `local` but not `kind` or `status`:
    the tabs of a screen must show every kind's number while one kind is
    selected. Search tiers and internal providers are not counted, since the
    catalogue screen does not show them.
    """

    counts: dict[str, ModelKindCount]


class AliasTargetResponse(ResponseModel):
    """A model an alias may be served by, as the admin surface shows it.

    Not the same shape as `ModelAdminResponse`: no provider, no prices, no
    upstream name — an administrator retargeting an alias is choosing between
    models, and nothing else on this screen is about the counterparty.
    """

    id: uuid.UUID
    name: str
    kind: str
    is_active: bool
    #: Order of preference (0 first). What `first_available` follows and what
    #: ties fall back to under the other rules.
    position: int = 0
    #: Relative share under the `weighted` rule.
    weight: int = 1
    #: Whether this target can serve a request right now, and if not why — the
    #: same reasons, from the same function, as the alias-level status.
    available: bool = True
    unavailable_reason: str | None = None
    #: The circuit breaker's view of this target in the serving process:
    #: `closed`, `open` (skipped for a cool-down after repeated failures) or
    #: `probing` (one request is being let through to test it). Per process and
    #: in memory, so with several workers it is the answering worker's view.
    #: Only meaningful when the alias has more than one target.
    breaker_state: str = "closed"


class AliasResponse(ResponseModel):
    """One alias, as the Routing page shows it."""

    id: uuid.UUID
    name: str
    display_name: str | None
    description: str | None
    kind: str
    is_active: bool
    is_public: bool
    #: The first target in the operator's order, or null when the alias has
    #: none (one of the states an alias can be in, ADR 0101 decision 5, rather
    #: than an error). Kept for clients written before routing; `targets` is the
    #: whole route.
    target: AliasTargetResponse | None
    #: Every target, in order.
    targets: list[AliasTargetResponse] = Field(default_factory=list)
    #: How a request picks among `targets`: `first_available`, `weighted` or
    #: `cheapest`.
    route_rule: str = "first_available"
    #: How long a session stays on the target that served it; 0 is off.
    route_sticky_ttl_seconds: int = 3600
    #: How `cheapest` weighs input against output rates (input * this +
    #: output * that). 1:1 by default.
    route_price_input_weight: int = 1
    route_price_output_weight: int = 1
    #: Overrides of the deployment's routing defaults for this alias; null
    #: inherits (see `RoutingSettingsResponse`). `route_error_mode` is
    #: `standard`, `passthrough` or `all`.
    route_error_mode: str | None = None
    route_max_attempts: int | None = None
    route_breaker_failures: int | None = None
    route_breaker_cooldown_seconds: int | None = None
    route_breaker_first_byte_seconds: int | None = None
    #: `available` while at least one target can serve, otherwise `unavailable`
    #: with `unavailable_reason` set to one of `target_deleted`,
    #: `target_inactive`, `target_provider_inactive`.
    status: str
    unavailable_reason: str | None = None
    granted_to: list[str] = Field(default_factory=list)
    granted_to_users: list[str] = Field(default_factory=list)
    created_at: datetime


class RoutingSettingsResponse(ResponseModel):
    """The deployment-wide defaults for routed aliases.

    An alias (or, for `error_mode`, a served model) overrides any of these. They
    never apply to a direct call or an alias with one target, which relay every
    error.
    """

    #: `standard` falls back on connection errors, timeouts, 5xx, 408, 429 and
    #: credential or balance refusals (401, 402, billing 403) and relays other
    #: errors; `passthrough` relays every upstream answer; `all` moves on from
    #: every error status.
    error_mode: ErrorMode
    #: Targets tried for one request, at most.
    max_attempts: int
    #: Consecutive failures that mark a target down.
    breaker_failures: int
    #: Seconds a down target is skipped before one request tests it.
    breaker_cooldown_seconds: int
    #: Seconds a streamed request waits for its first byte before the target
    #: counts as hung.
    breaker_first_byte_seconds: int
    updated_at: datetime | None = None


class RoutingSettingsUpdate(BaseModel):
    """Every field optional; only what is sent changes."""

    error_mode: ErrorMode | None = None
    max_attempts: int | None = Field(default=None, ge=1, le=8)
    breaker_failures: int | None = Field(default=None, ge=1, le=100)
    breaker_cooldown_seconds: int | None = Field(default=None, ge=1, le=86_400)
    breaker_first_byte_seconds: int | None = Field(default=None, ge=1, le=3_600)


class AliasTargetInput(BaseModel):
    """One target in a create or update: which model, and its weight."""

    model_id: uuid.UUID
    weight: int = Field(default=1, ge=1, le=1000)


#: A bound on a route, matching `routing.MAX_ATTEMPTS`' spirit: more targets than
#: a request will ever try is configuration nobody can reason about.
MAX_ALIAS_TARGETS = 16


class AliasCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)

    _name_is_not_reserved = field_validator("name")(_no_my_prefix)
    display_name: str | None = Field(default=None, max_length=255)
    description: str | None = None
    #: The one model this alias serves — the single-target spelling, kept. Send
    #: this **or** `targets`. Must exist, must not be an alias, and must be
    #: active — all checked in the save path rather than by the schema, because
    #: each is a fact about another row.
    target_model_id: uuid.UUID | None = None
    #: The ordered route (position is the index). Same checks per entry.
    targets: list[AliasTargetInput] | None = Field(default=None, max_length=MAX_ALIAS_TARGETS)
    route_rule: str = Field(default="first_available", max_length=32)
    route_sticky_ttl_seconds: int = Field(default=3600, ge=0, le=2_592_000)
    route_price_input_weight: int = Field(default=1, ge=1, le=1000)
    route_price_output_weight: int = Field(default=1, ge=1, le=1000)
    route_error_mode: ErrorMode | None = None
    route_max_attempts: int | None = Field(default=None, ge=1, le=8)
    route_breaker_failures: int | None = Field(default=None, ge=1, le=100)
    route_breaker_cooldown_seconds: int | None = Field(default=None, ge=1, le=86_400)
    route_breaker_first_byte_seconds: int | None = Field(default=None, ge=1, le=3_600)
    is_active: bool = True
    # Defaults closed, as for a model (ADR 0045): widening access is a decision,
    # and granting an alias is how a caller gets a model they cannot otherwise
    # reach.
    is_public: bool = False

    @model_validator(mode="after")
    def _one_way_to_name_targets(self) -> AliasCreateRequest:
        if (self.target_model_id is None) == (self.targets is None):
            raise ValueError("send exactly one of 'target_model_id' and 'targets'")
        if self.targets is not None and not self.targets:
            raise ValueError("'targets' must name at least one model")
        return self


class AliasUpdateRequest(BaseModel):
    """Every field optional; only what is sent is changed.

    ``name`` **is** editable here, unlike a model's. Nothing denormalises an
    alias name into the ledger — `usage_records.requested_model` is a copy of a
    string, not a foreign key — and a stable name is the whole point of an
    alias, so being unable to fix a typo in one would be its own kind of bug.

    ``targets`` replaces the whole route; ``target_model_id`` replaces it with
    that one model (weight 1). Sending both is refused.
    """

    name: str | None = Field(default=None, min_length=1, max_length=255)

    _name_is_not_reserved = field_validator("name")(_no_my_prefix)
    display_name: str | None = Field(default=None, max_length=255)
    description: str | None = None
    target_model_id: uuid.UUID | None = None
    targets: list[AliasTargetInput] | None = Field(default=None, max_length=MAX_ALIAS_TARGETS)
    route_rule: str | None = Field(default=None, max_length=32)
    route_sticky_ttl_seconds: int | None = Field(default=None, ge=0, le=2_592_000)
    route_price_input_weight: int | None = Field(default=None, ge=1, le=1000)
    route_price_output_weight: int | None = Field(default=None, ge=1, le=1000)
    #: For these five, an explicit null clears the override (inherit).
    route_error_mode: ErrorMode | None = None
    route_max_attempts: int | None = Field(default=None, ge=1, le=8)
    route_breaker_failures: int | None = Field(default=None, ge=1, le=100)
    route_breaker_cooldown_seconds: int | None = Field(default=None, ge=1, le=86_400)
    route_breaker_first_byte_seconds: int | None = Field(default=None, ge=1, le=3_600)
    is_active: bool | None = None
    is_public: bool | None = None

    @model_validator(mode="after")
    def _one_way_to_name_targets(self) -> AliasUpdateRequest:
        if self.target_model_id is not None and self.targets is not None:
            raise ValueError("send only one of 'target_model_id' and 'targets'")
        if self.targets is not None and not self.targets:
            raise ValueError("'targets' must name at least one model")
        return self


class IdentityProviderResponse(ResponseModel):
    """A provider row. The secret is never returned — only whether one is set."""

    id: uuid.UUID
    name: str
    issuer: str
    client_id: str
    has_client_secret: bool = True
    scopes: list[str]
    groups_claim: str
    fetch_userinfo: bool
    group_mappings: list[OidcMappingRule]
    link_by_email: bool
    group_sync: Literal["every_login", "first_login", "never"]
    is_enabled: bool
    source: str
    internal_base_url: str = ""
    logout_url: str = ""
    #: What signing out will use when logout_url is empty (shown as a hint).
    default_logout_url: str = ""
    kind: str = "generic"
    group_source: Literal["claim", "directory", "none"] = "claim"
    admin_source: Literal["console", "claim"] = "console"
    admin_claim: str = "groups"
    admin_values: list[str] = Field(default_factory=list)
    sync_adapter: str = "none"
    sync_interval_minutes: int = 60
    sync_deprovision: Literal["disable", "ignore"] = "disable"
    sync_create_users: bool = True
    sync_confirmed: bool = False
    #: What this kind of directory can do; the console shows only these controls.
    capabilities: dict[str, Any] = Field(default_factory=dict)
    #: People signed in under this row's issuer, disabled or not (ADR 0093
    #: §14): what tells an operator a disabled previous row is still worth
    #: keeping the read-only card open on, versus one nobody ever used.
    user_count: int = 0
    #: A disabled previous provider nobody signed in through can be removed
    #: from the console. False for the enabled row, the environment fallback,
    #: and any row `kept_reason` explains.
    removable: bool = False
    #: Why a disabled row is kept ("Kept: 3 people signed in with it ..."); empty
    #: when it is removable, or when there is nothing to explain (enabled row).
    kept_reason: str = ""


class EmailSettingsResponse(ResponseModel):
    host: str
    port: int
    username: str
    from_address: str
    has_password: bool
    source: str
    enabled: bool


class EmailTestRequest(BaseModel):
    to: str = Field(min_length=3, max_length=255)


class EmailTestResponse(ResponseModel):
    ok: bool
    detail: str


class GroupCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=500)


class GroupMemberAddRequest(BaseModel):
    user_id: uuid.UUID


class GroupAdminResponse(ResponseModel):
    id: uuid.UUID
    name: str
    description: str | None
    source: str
    is_active: bool
    # ADR 0096: the two capability flags the Groups page shows as toggles.
    # False by default; a flag grants a capability and never withholds one.
    code_agents_allowed: bool = False
    api_keys_allowed: bool = False
    local_connectors_allowed: bool = False
    byok_allowed: bool = False
    console_allowed: bool = True
    member_count: int
    #: Every model name this group may use, aliases included — they are rows of
    #: the same table, and granting an alias is the point of having one.
    models: list[str]
    #: The subset of `models` that is an **alias** (ADR 0101). Sent alongside
    #: rather than instead, so the console can badge them without a second
    #: query per group: "which names is this group allowed to send" and "which
    #: of those are names we defined" are one list and a set drawn from it.
    aliases: list[str] = Field(default_factory=list)
    #: The search backend this group searches through on ``POST /v1/search``,
    #: by model-row name. Null is Off: a request that names no backend is
    #: refused; one that names a backend the group is granted still works.
    search_backend: str | None = None


class GroupUpdateRequest(BaseModel):
    """What an administrator may change about an existing group.

    ADR 0096 adds the two capability toggles; only the flags are editable
    today (the console has never been able to edit ``is_active`` or
    ``description`` in place, and that is not this change's to fix).
    """

    model_config = ConfigDict(extra="forbid")

    code_agents_allowed: bool | None = None
    api_keys_allowed: bool | None = None
    local_connectors_allowed: bool | None = None
    byok_allowed: bool | None = None
    console_allowed: bool | None = None


class GroupCapabilityBulkResponse(ResponseModel):
    """What the bulk flip did (ADR 0096, amended): how many groups the
    statement touched, which is also the audit row's ``count``."""

    updated: int


class GroupCapabilityBulkRequest(BaseModel):
    """``POST /admin/groups/capabilities`` (ADR 0096, amended): flip one
    capability's flag on every group, from the Settings screen's two bulk
    actions. Applied in one transaction, audited once."""

    capability: Literal["code_agents", "api_keys", "local_connectors", "byok", "console"]
    value: bool


class SeenGroupResponse(ResponseModel):
    """A group name a directory reported that no group here carries yet."""

    id: uuid.UUID
    name: str
    issuer: str
    #: The identity provider row with that issuer, by name; null when none has.
    provider: str | None
    #: People whose last sign-in carried this name.
    people: int
    first_seen_at: datetime
    last_seen_at: datetime
    dismissed: bool


class SeenGroupPage(Page[SeenGroupResponse]):
    #: GATEWAY_OIDC__GROUP_IMPORT: "manual" lists names here; "auto" creates
    #: them at sign-in, so this list only holds what was seen before a switch.
    group_import: Literal["manual", "auto"]
    #: GATEWAY_OIDC__DEFAULT_GROUP, empty when off: the console names it.
    default_group: str


class SeenGroupImportResponse(ResponseModel):
    group: GroupAdminResponse
    #: People granted the group now, from what their last sign-in carried.
    members_added: int
    #: "now", or "next_login" when the provider's group answer does not apply
    #: at every login and so cannot be applied from a past one.
    applied: Literal["now", "next_login"]


class SeenGroupMapRequest(BaseModel):
    """``POST /admin/groups/seen/{id}/map``: decide what an IdP name grants.

    One endpoint for the three answers: ``new_same_name`` (create a local
    group of the same name), ``new_named`` (create one under ``name``),
    ``existing`` (map onto the group ``group_id`` names). Under the
    mapping-only rule every answer appends the mapping — the group alone
    would never resolve."""

    target: Literal["new_same_name", "new_named", "existing"]
    name: str | None = Field(default=None, max_length=255)
    group_id: uuid.UUID | None = None
    reason: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _target_carries_its_argument(self) -> SeenGroupMapRequest:
        if self.target == "new_named" and not (self.name or "").strip():
            raise ValueError("target 'new_named' needs a name to create")
        if self.target == "existing" and self.group_id is None:
            raise ValueError("target 'existing' needs the group_id to map onto")
        if self.target == "new_same_name" and (self.name or self.group_id):
            raise ValueError("target 'new_same_name' takes neither name nor group_id")
        if self.target == "new_named" and self.group_id is not None:
            raise ValueError("target 'new_named' takes no group_id")
        return self


class GroupSearchBackendRequest(BaseModel):
    """Choose the search backend a group searches with, or switch it off.

    ``model_id`` is the backend's anchor row. Setting it also grants the
    backend to the group and removes the grant of the one it replaces. Null is
    Off: it clears the default and removes that backend's grant, leaving the
    group's other grants as they are.
    """

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    model_id: uuid.UUID | None = None


class UserAdminResponse(ResponseModel):
    id: uuid.UUID
    email: str | None
    display_name: str | None
    #: The directory's own name for this person, `preferred_username`. Distinct
    #: from `display_name`: this is the name an administrator created the
    #: account under and will search for. Null for a local account, and null
    #: for a directory account that has not signed in since the column existed
    #: — the claim only arrives with a login.
    username: str | None = None
    issuer: str
    subject: str
    is_active: bool
    is_admin: bool
    # True when the account can sign in with a password (ADR 0043). The hash
    # itself never leaves the database; the fact of its existence is what the
    # console's user screen needs.
    has_password: bool = False
    # The directories that also name this account (ADR 0056), by issuer. A
    # linked account has two doors, and an operator reading a user screen that
    # says only "has a password" would not know the second one exists.
    linked_identities: list[str] = Field(default_factory=list)
    # The login at the enabled bundled provider this account answers through
    # (ADR 0093 §8): the `external_id` of the directory entry bound to this
    # user there — the key every Authelia operation goes through. Null when
    # the deployment's enabled provider is external, or this person has no
    # bundled login. A pending user (§3.1) has neither an issuer of its own
    # nor a linked identity, yet carries a login from the moment it was
    # created — which is exactly why this is stated outright rather than left
    # for the console to infer from `issuer`/`linked_identities` (whose answer
    # wrongly says "no login", and one more Create sign-in then makes a second
    # login and a second directory entry for the same person).
    bundled_login: str | None = None
    groups: list[str]
    # ADR 0096: which capabilities this person effectively holds, so the
    # Users page can badge a chat-only person. Null when the listing did not
    # ask (the group-members route), which is how the console tells "no
    # answer" from "chat only".
    code_agents_allowed: bool | None = None
    api_keys_allowed: bool | None = None
    local_connectors_allowed: bool | None = None
    byok_allowed: bool | None = None
    console_allowed: bool | None = None
    # Who granted *this* person's membership of the group being listed (ADR
    # 0057): "manual" for an administrator's grant, "oidc" for the directory's.
    # Only the group-members route can answer it — a user has many memberships
    # and the question is per group — so it is None everywhere else rather than
    # a value that would be a guess.
    membership_source: str | None = None
    default_billing_group: str | None
    active_key_count: int
    last_login_at: datetime | None
    #: Who deactivated the account ("manual", "directory", or "approval" for
    #: the join queue). The console's Awaiting-approval badge reads this, not
    #: bare inactivity.
    deactivated_by: str | None = None
    #: When this person was invited (ADR 0095). The console's Invited badge
    #: and its expiry marker read this.
    invited_at: datetime | None = None
    #: Set only by `PATCH /admin/users/{id}` when it just tried to sync
    #: Authelia's own `disabled` flag and that write failed — the gateway
    #: side of the same action already stands regardless. `None` on a
    #: successful sync, and on every other response this schema serves
    #: (the list, `create_user`, …), which never set it at all. The console
    #: shows `authelia_sync_message` and resending the same PATCH is the
    #: retry (ADR 0093 §9.1).
    authelia_sync: Literal["failed"] | None = None
    authelia_sync_message: str | None = None


class UserStatusCounts(ResponseModel):
    """The Users page's filter-chip counts (ADR 0095 §7)."""

    awaiting_approval: int = 0
    invited: int = 0
    active: int = 0
    disabled: int = 0


def _clean_optional_text(value: str | None) -> str | None:
    """Strip surrounding whitespace; an empty result clears the field.

    A PATCH that means "no value here" should write ``NULL``, not an empty
    string — the two render differently in the console (blank versus unset)
    and only the first is honest about what the row holds.
    """
    if value is None:
        return None
    value = value.strip()
    return value or None


def _well_formed_email(value: str | None) -> str | None:
    """The same shape check ``create_user`` applies, so both doors agree.

    Deliberately shallow — one ``@`` with something on both sides — because a
    stricter parser rejects real addresses (quoted local parts, IDN) that the
    deployment's own mail path would accept. The column is indexed, not
    unique: an address two accounts share is a data state, not a refusal.
    """
    if value is None:
        return None
    if "@" not in value or value.startswith("@") or value.endswith("@"):
        raise ValueError("A valid email address is required.")
    return value


class UserUpdateRequest(BaseModel):
    """Everything an administrator may change about one account.

    What is deliberately absent: ``issuer`` and ``subject``. The pair *is* the
    login identity (``uq_users_issuer_subject``) — rewriting it would re-key
    the person, sever their memberships' meaning and re-provision them as a
    stranger at the next login. Pydantic ignores unknown keys, so a client that
    sends them gets an edit of the fields it did send and no error about the
    ones it did not; identity is simply not on offer here.

    The profile fields are optional in the PATCH sense: absent leaves the
    column alone, an explicit ``null`` (or an empty string, which the
    validators fold to ``null``) clears it. A cleared field is also recorded
    as administrator-edited — "no display name" is a decision too, and the
    directory disagreeing at the next login would undo it.
    """

    is_active: bool | None = None
    is_admin: bool | None = None
    email: Annotated[
        str | None, AfterValidator(_clean_optional_text), AfterValidator(_well_formed_email)
    ] = Field(default=None, max_length=320)
    display_name: Annotated[str | None, AfterValidator(_clean_optional_text)] = Field(
        default=None, max_length=255
    )
    #: The directory's own name for this person — editable here like the other
    #: profile fields, and (uniquely among them) watched by
    #: ``sync_user_from_claims``'s backfill clause, which must therefore treat
    #: an edited value as settled rather than as a divergence to provision over.
    username: Annotated[str | None, AfterValidator(_clean_optional_text)] = Field(
        default=None, max_length=255
    )


class BundledUserCreateRequest(BaseModel):
    """``POST /admin/users``, bundled Authelia only (ADR 0093 §8.1/§8.2).

    ``groups`` are console groups — ``manual`` memberships, granted the same
    way a pre-assigned directory group is — never Authelia file groups, which
    stop being administrator-editable at all (§8.3, every entry is
    ``["users"]``). The shape check here is deliberately shallow, the same
    one ``UserUpdateRequest.email`` applies; ``UsersFile.create``'s stricter
    §6.1 validator is what actually decides whether the login file will
    accept the address, and duplicating its rules into the request schema
    would only let the two quietly disagree later.
    """

    login: str = Field(min_length=1, max_length=64)
    display_name: str = Field(default="", max_length=255)
    email: Annotated[str, AfterValidator(_well_formed_email)] = Field(max_length=320)
    groups: list[str] = Field(default_factory=list, max_length=100)


class BundledUserCreatedResponse(UserAdminResponse):
    """Includes the one-time password, shown once (§8.1)."""

    password: str


class UserCreateRequest(BaseModel):
    """``POST /admin/users`` for either account backend (ADR 0095).

    The bundled Authelia backend needs ``login`` (and makes the password);
    every other provider invites by email and the login is refused — it is
    the directory's to mint, not the console's. ``send_email`` pastes nothing:
    it sends the invite text through the configured SMTP, and is refused when
    mail is not configured.
    """

    login: str | None = Field(default=None, max_length=64)
    display_name: str = Field(default="", max_length=255)
    email: str | None = Field(default=None, max_length=320)
    groups: list[str] = Field(default_factory=list, max_length=100)
    send_email: bool = False


class InvitedUserResponse(ResponseModel):
    """An invitation for a provider that creates no logins (ADR 0095).

    ``sign_in_url`` is where the invitee signs in: the chat when one is
    deployed, else the console. ``invite_text`` is the ready-to-paste
    paragraph; ``email_sent`` says whether ``send_email`` delivered it.
    """

    user: UserAdminResponse
    sign_in_url: str
    invite_text: str
    email_sent: bool = False
    # Set when `send_email` was asked for but delivery failed: the invitation
    # itself stands (201), and the console falls back to Copy invite text.
    email_error: str | None = None


class InviteTextResponse(ResponseModel):
    """A regenerated invitation text (ADR 0095).

    Re-issuing re-stamps ``invited_at``: copying the text to resend it *is*
    re-inviting, and an expired invite becomes claimable again.
    """

    sign_in_url: str
    invite_text: str


class SignInCreateRequest(BaseModel):
    """``POST /admin/users/{id}/sign-in``: a bundled login for an existing
    gateway user who has none yet (§8.1's "Create sign-in" — the
    after-a-switch and after-break-glass case)."""

    login: str = Field(min_length=1, max_length=64)


class PasswordResetResponse(ResponseModel):
    password: str


class MergePreviewResponse(ResponseModel):
    """``GET /admin/users/{source}/merge-preview?into=`` (ADR 0093 §7.1): the
    dry run the console shows before an operator can even reach the typed
    confirmation."""

    source_id: uuid.UUID
    target_id: uuid.UUID
    counts: dict[str, int]
    identities_moving: list[IdentityRef]
    identities_dropped: list[IdentityRef]
    resulting_is_admin: bool
    bundled_logins_disabled: list[str]
    #: A `limit_rules`/`redaction_rules` row the source holds that collides
    #: with one the target already has (same metric/window/period, or -- for
    #: `redaction_rules` -- any at all): kept as the target's, the source's
    #: dropped rather than moved. Already excluded from `counts`.
    duplicate_rules_dropped: int
    chat_note: str


class MergeRequest(BaseModel):
    """``POST /admin/users/{source}/merge``. ``confirm`` must equal the
    source's email, or its id when it has none -- typed by hand, not a
    checkbox, because this is irreversible."""

    into: uuid.UUID
    confirm: str
    #: Optional. Kept in the audit trail when given; the typed ``confirm`` above
    #: is the safeguard, not this.
    reason: str = Field(default="", max_length=500)


class MergeResponse(ResponseModel):
    target_id: uuid.UUID
    counts: dict[str, int]
    identities_dropped: list[IdentityRef]
    bundled_logins_disabled: list[str]
    duplicate_rules_dropped: int


class ChatSharedResource(ResponseModel):
    """One resource of this person that someone else can see, named, with who
    can see it (§9.2: "every resource of the user that someone else can see,
    named, with who can see it") -- passed through from the chat's own
    erasure preview verbatim, not recomputed here."""

    kind: str
    id: str
    title: str
    audience: str


class DeletePreviewResponse(ResponseModel):
    """``GET /admin/users/{id}/delete-preview`` (ADR 0093 §9.2). The dialog
    shows this verbatim before the confirmation.
    """

    user_id: uuid.UUID
    gateway_counts: dict[str, int]
    #: The bundled Authelia login bound to this account, if any.
    bundled_login: str | None
    #: `None` when the chat could not be reached at all -- shown as "chat
    #: counts unavailable; the erasure will be queued and retried" rather
    #: than blocking the preview on it.
    chat_counts: dict[str, int] | None
    chat_reachable: bool
    #: `False` for a gateway with no chat (not enabled, no URL, no chat client):
    #: there is nothing to count or erase outside the gateway.
    has_chat: bool
    #: Named and audienced, per `ChatSharedResource`'s own doc comment.
    #: `DELETE` refuses without `confirm_shared_loss` while this (or the
    #: legacy count below) is non-empty.
    shared: list[ChatSharedResource]
    #: `bool(shared) or bool(chat_unattributed_legacy_shares)` -- kept
    #: alongside `shared` rather than left for the console to recompute, since
    #: the legacy count is a system-wide caveat with no resource to name.
    shared_with_others: bool
    chat_unattributed_legacy_shares: int


class DeleteUserRequest(BaseModel):
    #: Required (true) once the preview reports `shared_with_others`;
    #: otherwise ignored. §9.2: "delete isn't refused because of shares... the
    #: tick box makes the consequence explicit instead."
    confirm_shared_loss: bool = False


class DeleteUserResponse(ResponseModel):
    #: `None` when the gateway has no chat: nothing was queued.
    erasure_id: uuid.UUID | None
    #: Whether the chat confirmed inline, right after the commit -- `False`
    #: means it is `pending` and the retry loop has it now. `None` when the
    #: gateway has no chat.
    chat_erasure_done: bool | None


class PendingErasuresResponse(ResponseModel):
    """``GET /admin/erasures/pending`` (ADR 0093 §9.3): the Users page's own
    banner, "N erasures waiting for the chat", while any are pending."""

    pending: int


class OidcMappingRule(BaseModel):
    """One IdP group → local group mapping (ADR 0048)."""

    idp: str = Field(min_length=1, max_length=255)
    local: str = Field(min_length=1, max_length=255)


class OidcPolicyUpdateRequest(BaseModel):
    """A new identity-policy decision.

    Unset fields are ``null`` on the stored row, which means "the environment
    decides this one" — a row can turn one knob without restating the
    deployment's other answers.
    """

    auto_provision: bool | None = None
    # Only meaningful while auto-provisioning is off; the API refuses it
    # alongside `auto_provision: true`, where it would silently never apply.
    unknown_user_policy: Literal["refuse", "create_inactive"] | None = None
    # ADR 0095: one join mode supersedes the two knobs above. Refused
    # alongside either of them in the same payload, where it would silently
    # win and they would silently never apply.
    join_mode: Literal["open", "approval", "invite", "group"] | None = None
    # The local group names `group` mode admits. Only meaningful in `group`
    # mode; the API refuses it (and `group_fallback`) elsewhere.
    required_groups: list[str] | None = None
    group_fallback: Literal["refuse", "approval"] | None = None
    groups_claim: str | None = Field(default=None, min_length=1, max_length=255)
    group_mappings: list[OidcMappingRule] | None = None
    # ADR 0096 (amended): the default flag new groups are created with —
    # `on` or `off`; the 0.7.x `everyone`/`groups` spellings still save
    # (meaning on/off) for one release, with a deprecation warning logged.
    # Null clears back to the environment (GATEWAY_ACCESS__*).
    code_agents_mode: Literal["on", "off", "everyone", "groups"] | None = None
    api_keys_mode: Literal["on", "off", "everyone", "groups"] | None = None
    local_connectors_mode: Literal["on", "off", "everyone", "groups"] | None = None
    # Bring your own key: the default new groups get (baseline off), and the
    # switch that lifts the network guard on private providers' base URLs.
    byok_mode: Literal["on", "off", "everyone", "groups"] | None = None
    console_mode: Literal["on", "off", "everyone", "groups"] | None = None
    byok_private_networks: bool | None = None
    reason: str = Field(default="", max_length=500)


class OidcPolicyChange(ResponseModel):
    reason: str
    changed_at: datetime
    changed_by: str | None = None


class OidcPolicyPreviewResponse(ResponseModel):
    """What saving this group gate would do (ADR 0095 §7), and what a bulk
    capability flip would do (ADR 0096, amended): people counted over
    effective memberships, in SQL.

    ``would_be_refused`` counts active, non-admin accounts holding none of
    the named (active) groups — the people who lose access at their next
    request. ``admins_exempt`` counts the administrators the gate stands
    aside for.

    A bulk preview fills exactly one of ``would_gain`` / ``would_lose``:
    the active, non-admin people who would gain or lose that capability —
    "how many" is the confirm dialog's whole content. Admins are exempt,
    so they never count. Both are None for a join-mode preview.
    """

    active_users: int
    would_be_refused: int
    admins_exempt: int
    would_gain: int | None = None
    would_lose: int | None = None


class OidcPolicyResponse(ResponseModel):
    """The policy in force on this worker, and where each part came from."""

    auto_provision: bool
    unknown_user_policy: Literal["refuse", "create_inactive"]
    # ADR 0095: the join answer, and the group gate's local names. The two
    # fields above are the derived legacy view, kept one release.
    join_mode: str
    required_groups: list[str] = Field(default_factory=list)
    group_fallback: str = "refuse"
    groups_claim: str
    group_mappings: list[OidcMappingRule]
    # ADR 0096 (amended): the default flag new groups are created with,
    # folded like the rest — the canonical `on`/`off`, with the 0.7.x
    # `everyone`/`groups` still readable for one release.
    code_agents_mode: str = "on"
    api_keys_mode: str = "on"
    local_connectors_mode: str = "on"
    byok_mode: str = "off"
    console_mode: str = "on"
    byok_private_networks: bool = False
    # "console" when any field is a stored decision, "environment" otherwise;
    # `sources` says which, per field — "the console says X and the
    # environment says Y" is otherwise invisible.
    source: str
    sources: dict[str, str] = Field(default_factory=dict)
    configured: OidcPolicyChange | None = None
    # How long a saved change may take to reach every worker (the poll
    # interval). Reported rather than implied: a change that looks instant and
    # is not is worse than one that says how long it takes.
    propagation_seconds: float = 0.0


class LimitRuleCreateRequest(BaseModel):
    name: str = Field(default="", max_length=255)
    scope: Literal["global", "group", "user", "api_key"]
    scope_id: uuid.UUID | None = None
    # "aggregate" caps the scope's total; "each_member" caps each member's own
    # usage billed to the group (ADR 0098). Only meaningful for group scope —
    # the route refuses it elsewhere with a readable 400, and the database
    # refuses it regardless of writer. "each_user" caps every person's own
    # total across all their usage and is likewise global-scope only.
    applies_to: Literal["aggregate", "each_member", "each_user"] = "aggregate"
    # On a user rule only: the person's ceiling replaces every global each-user
    # rule with the same metric and window (higher or lower), instead of being
    # added to it. The route refuses it on any other scope with a 400, the
    # database regardless of writer.
    overrides_each_user: bool = False
    # Limit the rule to the requests one provider or one model serves ("each user
    # at most EUR 20 a month on Anthropic"). Both may be given; the model must
    # then belong to the provider. Not editable afterwards, like the window: the
    # filter decides the counter, so changing it would abandon the consumption.
    provider_id: uuid.UUID | None = None
    model_id: uuid.UUID | None = None
    # `own_search_requests` bounds **volume, not spend**: it counts calls to
    # our own web-search backends, whose per-request prices differ by more than
    # an order of magnitude between tiers (Exa `deep-reasoning` against
    # `instant`, Linkup `deep` against `flash`). A caller setting one is
    # limiting how many searches happen, not how much they cost, and every
    # surface that offers this has to say so — see
    # `LimitMetric.OWN_SEARCH_REQUESTS`.
    metric: Literal["requests", "tokens", "cost", "own_search_requests"]
    # A rolling window ("EUR 1 every 6 hours") or a calendar period ("EUR 5 per
    # month", resetting at local midnight on the 1st). Exactly one, enforced below
    # as well as by ck_limit_rules_one_window_kind — a database error is correct
    # but not a good explanation.
    window_seconds: int | None = Field(default=None, ge=1, le=366 * 86_400)
    period: Literal["day", "week", "month", "quarter", "year"] | None = None
    limit_value: Money = Field(ge=0)
    is_active: bool = True

    @model_validator(mode="after")
    def _exactly_one_window(self) -> LimitRuleCreateRequest:
        if (self.window_seconds is None) == (self.period is None):
            raise ValueError(
                "give either window_seconds (a rolling window) or period (a calendar "
                "budget), not both and not neither"
            )
        return self


class MyLimitCreateRequest(BaseModel):
    """A quota a user sets on themselves or on one of their own keys (ADR 0148).

    The same options as an administrator's rule, minus the scope: the caller, or
    the key named by ``api_key_id``. Per-member, per-user and override rules are
    not offered, and nothing here can loosen an administrator's ceiling.
    """

    name: str = Field(default="", max_length=255)
    api_key_id: uuid.UUID | None = None
    provider_id: uuid.UUID | None = None
    model_id: uuid.UUID | None = None
    #: The model by the name a caller sends, for clients that list models through
    #: ``/v1/models`` and so hold no model id. Not with ``model_id``.
    model_name: str | None = Field(default=None, max_length=255)
    metric: Literal["requests", "tokens", "cost", "own_search_requests"]
    window_seconds: int | None = Field(default=None, ge=1, le=366 * 86_400)
    period: Literal["day", "week", "month", "quarter", "year"] | None = None
    limit_value: Money = Field(ge=0)

    @model_validator(mode="after")
    def _exactly_one_window(self) -> MyLimitCreateRequest:
        if self.model_name is not None and self.model_id is not None:
            raise ValueError("give model_id or model_name, not both")
        if (self.window_seconds is None) == (self.period is None):
            raise ValueError(
                "give either window_seconds (a rolling window) or period (a calendar "
                "budget), not both and not neither"
            )
        return self


class MyLimitUpdateRequest(BaseModel):
    """Name and limit only: a user removes a quota of their own by deleting it.

    A rule that is switched off drops out of the list of rules that constrain
    them (ADR 0148), so there would be no way back to it.
    """

    name: str | None = Field(default=None, max_length=255)
    limit_value: Money | None = Field(default=None, ge=0)


class LimitRuleUpdateRequest(BaseModel):
    """No window changes.

    Editing a rule's window or scope would move its counter key, silently
    abandoning the consumption recorded so far — which reads to an operator as a
    quota that reset itself. Delete the rule and add the one you want, or reset it
    deliberately.
    """

    name: str | None = Field(default=None, max_length=255)
    limit_value: Money | None = Field(default=None, ge=0)
    is_active: bool | None = None


class LimitRuleResetRequest(BaseModel):
    """Set a rule's consumption back to zero, from now.

    The reason is optional and stored when given: zeroing a spending cap is a
    financially meaningful act, and "who raised whose budget, and why" is the
    first question asked afterwards. The reset row records who and when either way.
    """

    reason: str = Field(default="", max_length=500)
    #: Reset one user's consumption of a per-user rule (``each_member`` or
    #: ``each_user``) and nobody else's. Null resets the whole rule, for everyone.
    #: Refused (422) on a rule that is not per-user, 404 for a user who is not
    #: subject to it.
    user_id: uuid.UUID | None = None


class QuotaResetResponse(ResponseModel):
    id: uuid.UUID
    rule_id: uuid.UUID
    effective_at: datetime
    reason: str
    created_by: uuid.UUID | None
    # Null when the account has since been erased; the reset itself stays.
    created_by_email: str | None = None
    #: Null for a reset of the whole rule; else whose consumption it zeroed.
    user_id: uuid.UUID | None = None
    user_email: str | None = None


class UserQuotaEntry(ResponseModel):
    """One rule as it applies to one user (``GET /quota-usage/{user_id}``)."""

    rule_id: uuid.UUID
    rule_name: str
    #: "own" (a ``scope=user`` rule), "each_user" (global, per user),
    #: "each_member" (a group's, per member) or "shared" (a group's or the
    #: deployment's total, which the user only counts towards).
    kind: str
    scope: str
    #: The group's name for a group rule; null otherwise.
    scope_label: str | None = None
    #: Set when the rule limits one provider or model only.
    provider_name: str | None = None
    model_name: str | None = None
    metric: str
    limit_value: Money
    #: Null when the counter store could not be read: unknown, not zero.
    #: Spent plus ``reserved``.
    current_value: Money | None = None
    #: The part of ``current_value`` that requests still running have reserved
    #: and not yet spent; null when it cannot be told.
    reserved: Money | None = None
    #: current / limit as a whole percentage, uncapped; null with no value.
    percent: int | None = None
    window_label: str
    window_seconds: int | None = None
    period: str | None = None
    #: A calendar window's end; a rolling one's estimate of when its oldest
    #: counted traffic leaves it. Null when nothing is counted yet.
    resets_at: datetime | None = None
    #: True when *resets_at* is a rolling window's estimate rather than a boundary.
    resets_at_is_estimate: bool = False
    #: The latest reset that moved this user's counter (whole-rule or their own).
    last_reset_at: datetime | None = None
    last_reset_by_email: str | None = None
    last_reset_for_user: bool = False
    #: True where "Reset for this user" is offered: a per-user, enforced rule.
    can_reset_for_user: bool = False
    #: Set when a user rule with ``overrides_each_user`` replaces this each-user
    #: rule for this person; the rule is then not a budget they are held to.
    replaced_by_rule_id: uuid.UUID | None = None
    replaced_by_name: str | None = None


class UserQuotaSummary(ResponseModel):
    """One row of the Quota usage page: a user and their binding quota."""

    user_id: uuid.UUID
    email: str | None
    display_name: str | None
    is_active: bool
    rules: int
    #: The enforced rule with the highest percentage used; null when the user has
    #: no rule or no counter could be read.
    most_constrained: UserQuotaEntry | None = None


class UserQuotaUsage(ResponseModel):
    user_id: uuid.UUID
    email: str | None
    display_name: str | None
    entries: list[UserQuotaEntry]


class GroupUsageRow(ResponseModel):
    group_id: uuid.UUID | None
    group_name: str
    requests: int
    total_tokens: int
    cost: Money
    estimated_requests: int


# -- reporting ---------------------------------------------------------------
#
# Chargeback reporting: what a group spent in a calendar period, in a shape an
# administrator can hand to finance. Boundaries come from gateway.periods, the
# same function calendar quotas use (ADR 0024).


class PeriodResponse(ResponseModel):
    """The exact window a report covers.

    Echoed back in full because "August" is ambiguous until you say in which
    timezone, and a report whose boundaries are invisible cannot be reconciled
    against anything.
    """

    label: str
    kind: str | None
    start: datetime
    end: datetime
    timezone: str
    #: The same fact in a sentence a header, a CSV and a person can all carry:
    #: "Days are cut at 00:00 Europe/Rome (UTC+01:00 at the start of this
    #: period)". Providers' own dashboards usually cut at UTC, which is the
    #: usual reason a daily figure here differs from theirs. Nullable for older
    #: clients.
    days_cut: str | None = None


class RequestLogRow(ResponseModel):
    """One request, as the request log shows it: metadata only.

    There is deliberately no field here that could carry prompt or completion
    text, and none for the error message (a provider's error body can echo the
    prompt back). The row is built from named columns in
    ``gateway.request_log``, never from the ORM object, so a column added to
    ``usage_records`` later does not reach this response by accident.
    """

    request_id: str
    created_at: datetime
    user_id: uuid.UUID | None
    #: The person's email, falling back to their subject; null for an erased user.
    user_label: str | None
    group_id: uuid.UUID | None
    group_name: str | None
    #: The alias the caller asked for, when they asked for one; null otherwise.
    requested_model: str | None
    #: Which try this row is, when the alias has several targets (1 is the
    #: first target chosen). A request that fell back shows one row per attempt
    #: under one request id: the failed ones `upstream_error`, the last the one
    #: that served. Null for a direct call and a single-target alias.
    route_attempt: int | None = None
    #: The model that served it (the alias's target when an alias was used).
    model: str
    #: What the provider reported answering, when it said.
    upstream_model: str | None
    streamed: bool
    prompt_tokens: int
    completion_tokens: int
    cached_prompt_tokens: int
    cost: Money
    currency: str
    status: str
    #: A stable code saying why a request was refused or failed (for example
    #: ``redaction_timeout``); null when there is none. The code only: the message
    #: column stays out of this response.
    error_code: str | None = None
    latency_ms: int | None
    #: ``api_key`` when a gateway API key authenticated the request, ``token``
    #: when a sign-in token or session did.
    source: Literal["api_key", "token"]


class UsageReportRow(ResponseModel):
    key: str | None
    label: str
    requests: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    # Pictures generated. Present because an image row can legitimately show a
    # real cost against zero tokens, which reads as a bug unless the report
    # says what was actually bought (ADR 0030).
    images: int = 0
    # Provider-side web searches, charged per search on top of tokens
    # (ADR 0058). Reported for the reason `images` is: part of this cost was
    # not tokens, and a reader reconciling against a provider's invoice needs
    # the count the invoice is itemised by.
    searches: int = 0
    # Seconds of audio transcribed, the unit a speech-to-text model is billed
    # by (per minute). A row can show real cost against zero tokens for the
    # same reason an image row can.
    audio_seconds: Money = Decimal(0)
    # Searches *we* made, against a backend of our own (Exa, Jina, Staan,
    # Linkup). A separate figure from `searches` above and never folded into
    # it: one is the counterparty searching while serving a chat request, the
    # other is this deployment calling a search API, and a reader reconciling
    # against either invoice needs to know which they are looking at. Billed
    # per request from the backend's own price (`SearchPrice`), and that cost
    # is part of `cost`.
    own_searches: int = 0
    # How many of those had no price set for their backend, so they sit in
    # `cost` as zero. A search billed at a price of 0 ("billed out of band")
    # is not counted here: it was priced, at nothing.
    unpriced_own_searches: int = 0
    cost: Money
    # The native figure — what the model's price table produced, in its own
    # currency (ADR 0054). Present on model rows only: a model's rows share one
    # price currency, so the native sum means something; a group, user or day
    # mixes currencies and reports in the billing currency alone.
    native_cost: Money | None = None
    native_currency: str | None = None
    # Requests whose token counts the provider did not return and we inferred, and
    # requests where usage could not be determined at all. Kept separate from the
    # totals so a reader can see how much of the figure is measured.
    estimated_requests: int = 0
    # Of `estimated_requests`, those whose client hung up before the provider's
    # final usage frame. Counted apart because the cause is different: the
    # provider was not at fault, and the disclosure must not say it was.
    estimated_disconnected_requests: int = 0
    unavailable_requests: int = 0
    # How many of this row's requests arrived under a model alias (ADR 0101).
    # `key`/`label` are the **target** on those rows — billing follows it — so
    # without this a report cannot tell an operator how much of a model's spend
    # came in through a name callers chose, which is the question they ask after
    # granting one to a group.
    via_alias_requests: int = 0
    # Set only on a report with a ``split_by`` (the console's daily charts):
    # the second grouping key of this (key, split) cell, e.g. day + provider.
    split_key: str | None = None
    split_label: str | None = None


class CoverageGap(ResponseModel):
    """One reason some of a provider's requests are outside the comparison."""

    #: `in_progress`, `upstream_error`, `no_usage`, `estimated_disconnected`,
    #: `catalogue_priced`, `catalogue_fallback` or `other`.
    reason: str
    requests: int
    #: Our cost for those requests.
    cost: Money
    #: The reason in words, e.g. "priced from the catalogue".
    label: str


class BillingDrift(ResponseModel):
    """Our figure against the provider's, for one provider.

    **Per provider, and never summed across them.** A total mixes requests whose
    provider reports a cost with requests whose provider does not, so the two
    sides describe different sets of requests and the comparison is meaningless
    — it reads as a huge discrepancy when nothing is wrong. Currencies may differ
    between providers too, and this gateway does not convert.

    `requests` and `cost` cover **only** the requests that carried a provider
    figure, which is narrower than that provider's total spend: a request made
    before the provider named a plugin that reads its figure, or one the provider
    reported no cost for, is excluded from both sides rather than from one.
    """

    provider: str
    requests: int
    #: Ours, over the comparable requests only.
    cost: Money
    currency: str
    #: Theirs, in their unit's currency.
    upstream_cost: Money
    upstream_currency: str
    #: What this comparison does **not** cover, for the same provider and period:
    #: requests with no provider figure, by reason. Nullable and absent from
    #: older gateways; `[]` means everything was compared. Shown once per
    #: provider (on its first entry if it reports in several currencies).
    not_compared: list[CoverageGap] | None = None
    not_compared_requests: int | None = None
    not_compared_cost: Money | None = None
    #: The whole coverage line in plain words.
    coverage: str | None = None


class UsageReport(ResponseModel):
    period: PeriodResponse
    group_by: str
    #: The second dimension each row is also keyed by, when one was asked for.
    split_by: str | None = None
    currency: str
    rows: list[UsageReportRow]
    totals: UsageReportRow
    #: One entry per provider that reported a cost. Empty when none did.
    reconciliation: list[BillingDrift] = Field(default_factory=list)
    # Plain-language caveats about this particular report: estimated usage,
    # in-flight requests excluded, deleted subjects. Rendered verbatim by the UI so
    # a caveat is never lost in a redesign.
    disclosures: list[str] = Field(default_factory=list)


class RedactionServiceHealth(ResponseModel):
    """What the detection service says about itself, asked at read time.

    Asked rather than remembered: a service that was reachable at startup and is
    not reachable now is the failure that matters, and with ``fail_open`` false
    it means every request is currently being refused. That is not something to
    discover from a user's ticket.
    """

    reachable: bool
    detail: str = ""
    latency_ms: int | None = None
    engine: str | None = None
    engine_version: str | None = None
    #: Languages it can analyse, and the NER model backing each.
    languages: list[str] = Field(default_factory=list)
    models: dict[str, str] = Field(default_factory=dict)
    #: Served without an NER model, so fewer entities are found. Surfaced because
    #: "we detect less in Italian" is invisible otherwise.
    degraded_languages: list[str] = Field(default_factory=list)
    #: Every entity type it can detect, which is the superset any scope can ask
    #: for.
    entities: list[str] = Field(default_factory=list)
    #: The installed entities partitioned by recognizer family. Older detection
    #: services do not report these; the gateway then leaves `entities` alone.
    pattern_entities: list[str] = Field(default_factory=list)
    model_entities: list[str] = Field(default_factory=list)
    #: False on detection services that predate family selection. The gateway
    #: must not treat their unpartitioned entity list as narrowed support.
    family_partition: bool = False


class RedactionActivity(ResponseModel):
    """Evidence that it is working, not merely configured.

    The count of entities actually removed is the only figure that distinguishes
    a working redaction layer from one that is switched on and detecting nothing
    — a wrong language or too high a threshold both look like healthy silence.
    """

    window_seconds: int
    requests: int
    #: Requests that went through a redacting engine, whether or not it found
    #: anything.
    requests_redacted: int
    entities_redacted: int
    #: Engine names seen in the window. More than one means the configuration
    #: changed inside it.
    engines: list[str] = Field(default_factory=list)


class RedactionEngineOption(ResponseModel):
    """One installed engine, as something an admin can choose.

    Built from the registry rather than written out in the console, so installing
    an engine through the ``llmp.redactors`` entry point makes it selectable
    without a console release (ADR 0026, ADR 0033).
    """

    name: str
    label: str
    description: str
    #: Whether it calls a detection service. Decides what must be validated
    #: before it can be enabled, and whether "unreachable" means anything for it.
    needs_endpoint: bool = False
    #: Whether it removes anything at all. ``noop`` is a real recorded engine
    #: rather than an absence, so the console cannot derive this from the name
    #: without hardcoding that name.
    redacts: bool = True
    #: The engine currently in force.
    is_active: bool = False
    #: Null when it can be enabled. Otherwise the reason it cannot, in words —
    #: a missing endpoint, an unset placeholder key, a service not answering.
    #: Computed here so the console offers no button that the PATCH would refuse.
    blocked_reason: str | None = None


class RedactionConfigChange(ResponseModel):
    """Who last changed the engine, when, and why.

    Present only when the console set it. Rows are append-only, so this is the
    newest one; the trail behind it is not exposed yet because nothing asks for
    it, and the table keeps it either way.
    """

    engine: str
    #: Null leaves the Presidio sidecar's deployment default unchanged.
    presidio_pattern_matching: bool | None = None
    presidio_ner: bool | None = None
    spacy_enabled: bool | None = None
    gliner_enabled: bool | None = None
    reason: str
    changed_at: datetime
    #: Null once a user has been erased. The record of the change survives them,
    #: which is the point of the column being nullable rather than cascading.
    changed_by: str | None = None


class RedactionEngineRequest(BaseModel):
    """Enable one engine, or switch the layer off by naming ``noop``.

    One engine plus a reason and its Presidio family switches, deliberately. The
    endpoint, the placeholder key and the other detection parameters stay in the
    environment: the key is a secret whose rotation re-labels every transcript
    it ever labelled, and an endpoint that can be typed here is an endpoint that
    can be pointed at a logger.
    """

    engine: str = Field(min_length=1, max_length=64)
    #: Independently enable Presidio's regex/checksum recognizers. Null preserves
    #: the detector deployment's default for compatibility.
    presidio_pattern_matching: bool | None = None
    #: Independently enable Presidio named-entity recognition. Null preserves the
    #: detector deployment's default for compatibility.
    presidio_ner: bool | None = None
    #: The Detectors tab's switches for each NER engine. Null leaves it undecided.
    #: ``presidio_ner`` is then derived: on when either engine is on.
    spacy_enabled: bool | None = None
    gliner_enabled: bool | None = None
    #: Optional for every engine, `noop` included; recorded when given.
    reason: str = Field(default="", max_length=500)


class RedactionStatusResponse(ResponseModel):
    """The redaction layer as it is actually running.

    Everything except ``engine`` and the Presidio detector families still comes
    from process configuration read at startup (ADR 0012). ``engine`` is now an
    admin decision that may override it (ADR 0033), which is why ``source``
    exists: "the console says one thing and the environment says another" is
    otherwise invisible, and it is exactly the confusion a database override
    introduces.
    """

    #: The engine in force, taken from the constructed redactor rather than from
    #: the setting, so a mismatch cannot hide behind agreeing documentation.
    engine: str
    #: False when the engine redacts nothing: configured, and stripping nothing.
    enabled: bool
    endpoint: str | None = None
    #: Names the registry will accept. Kept alongside ``engines`` because it is
    #: the flat answer to "did my install register" and costs nothing.
    installed_engines: list[str] = Field(default_factory=list)
    #: Every installed engine as a choice, with what blocks each one.
    engines: list[RedactionEngineOption] = Field(default_factory=list)
    #: ``console`` when a stored decision is in force, ``environment`` otherwise.
    source: str = "environment"
    #: The stored decision, when there is one.
    configured: RedactionConfigChange | None = None
    #: How long another worker may still be running the previous engine after a
    #: change. Bounded by the resolver's poll interval and reported rather than
    #: implied, because a change that looks instant and is not is worse than one
    #: that says how long it takes.
    propagation_seconds: float = 0.0

    #: On failure: refuse the request, or forward it unredacted. Default false,
    #: and true deserves to be shown as a warning rather than a setting.
    fail_open: bool
    restore_in_response: bool
    #: Whether a tool call's arguments get their real values back too. Reported
    #: as configured; it only takes effect while ``restore_in_response`` is on.
    restore_in_tool_arguments: bool
    language: str
    score_threshold: float
    presidio_pattern_matching: bool | None = None
    presidio_ner: bool | None = None
    #: What is in force for each detector, after the stored decision and the defaults.
    #: The engine that redacts and was last in force, for "turn privacy on" to restore.
    restore_engine: str | None = None
    patterns_enabled: bool = True
    spacy_enabled: bool = True
    gliner_enabled: bool = True
    #: Null means "everything the engine offers" rather than "none". Superseded
    #: by ``policy`` and still reported, because a deployment that sets it is
    #: entitled to see the value it set.
    entity_types: list[str] | None = None
    #: What applies to a request no rule is narrower about: the catch-all rule
    #: when one exists, the environment's policy otherwise (ADR 0039). Read-only
    #: here — it is edited as a rule, like every other scope.
    policy: RedactionPolicy
    #: ``rule`` when a catch-all rule decides it, ``environment`` when nobody
    #: has written one and the deployment's own setting stands.
    policy_source: str = "environment"
    timeout_seconds: float
    cache_size: int
    #: Whether the HMAC key placeholders derive from is set. Never the key.
    placeholder_key_set: bool

    service: RedactionServiceHealth | None = None
    activity: RedactionActivity
    #: Plain-language problems with this configuration, computed here rather than
    #: in the console so the wording lives with the rule and can be tested. Same
    #: convention as a report's disclosures: rendered verbatim.
    warnings: list[str] = Field(default_factory=list)


# -- scoped redaction rules --------------------------------------------------
#
# One policy document per subject (ADR 0038). The shape is deliberately the
# quota rules': an operator who has set a spending cap already knows where the
# scope, the subject and the active flag live, and a second idiom for the same
# idea is one more thing to learn for nothing.

#: The five subjects a rule can name. Not ``LimitScope``: quotas scope to who
#: pays, redaction to the endpoint text reaches and the person who wrote it.
RedactionScopeName = Literal["all", "provider", "model", "group", "user", "api_key"]


class RedactionPreviewRequest(BaseModel):
    """A sample to run the real redaction path over, under one policy.

    ``policy`` is a draft as the form stands; ``policy_id`` a saved one. Omitted,
    the environment's policy applies.

    **This body is never logged.** It will contain real personal data within a
    week of shipping — an admin pastes the prompt that came back wrong — and a
    tool for inspecting redaction that writes the unredacted sample to a log file
    has defeated itself.
    """

    text: str = Field(min_length=1, max_length=20_000)
    policy_id: uuid.UUID | None = None
    policy: PolicyDefinition | None = None


class RedactionPreviewSpan(ResponseModel):
    """One thing the detector found, and what the policy says about it.

    ``mode`` and ``threshold`` are the policy's answers for this type, and
    ``allow_listed`` whether the matched text is exempt. They explain the
    rewrite; they do not decide it — ``entity_count`` on the response is what
    ``apply_spans`` actually replaced, and that is the authoritative number.
    """

    entity_type: str
    start: int
    end: int
    score: float
    mode: str
    threshold: float
    allow_listed: bool = False


class RedactionPreviewResponse(ResponseModel):
    """What the model would receive, and why.

    Item 4 of ADR 0037's "not done": until this existed, nothing anywhere showed
    an operator *which* spans were replaced. The Italian bug — a verb read as a
    name, the news site the user asked for read as identity — was only findable
    by reading an upstream request body.
    """

    engine: str
    #: The narrowest rule that contributed, and its id. Null when only the
    #: deployment policy applied.
    scope: RedactionScopeName | None = None
    rule_id: uuid.UUID | None = None
    #: The policy that was actually run, folded. Returned because a preview whose
    #: result surprises an operator is exactly when they need to see the inputs.
    policy: RedactionPolicy
    spans: list[RedactionPreviewSpan] = Field(default_factory=list)
    #: What the provider would receive. **Null when blocked**: nothing is
    #: rewritten in that case, and echoing the sample back would read as "this is
    #: what would be sent".
    redacted_text: str | None = None
    entity_count: int = 0
    #: True when the policy would refuse the request. Reported as a field on a
    #: 200, not as a 403 — this is a preview, and a preview that fails is a tool
    #: that looks broken at the moment it is working.
    blocked: bool = False
    blocked_reason: str | None = None
    #: Set when the engine in force cannot detect anything (``noop``), so an
    #: empty result is not read as "nothing here to redact".
    note: str | None = None


class DiscoveredModel(ResponseModel):
    """An upstream model the provider offers that we have not catalogued."""

    upstream_model: str
    suggested_name: str
    input_per_mtok: Money | None
    output_per_mtok: Money | None
    #: Per page, for an OCR model, whose token rates are zero and whose real
    #: price is this. Shown before adopting for the same reason the token rates
    #: are: an operator approving a price should see the one that will be charged.
    per_page: Money | None = None
    per_minute: Money | None = None
    #: Per million characters, for a speech model.
    per_mchar: Money | None = None
    #: Per image, and per megapixel above the first, for an image model.
    per_image: Money | None = None
    per_extra_megapixel: Money | None = None
    #: What a cached prompt token costs, per million, where the provider
    #: publishes it. Carried so the dialog can show a model's whole price line
    #: ("In 3.00 / Out 15.00 / Cache read 0.30") instead of only the two token
    #: rates; the import already stores both (`CataloguePrice`).
    cache_read_per_mtok: Money | None = None
    cache_write_per_mtok: Money | None = None
    #: Per request, for a search model (an Eden AI engine). Search is metered
    #: per request and priced in the backend's per-request history, not on a
    #: model price row; this is the figure the provider publishes for it.
    per_search: Money | None = None
    currency: str | None
    context_window: int | None
    #: The model's reply limit as the catalogue states it; imports onto
    #: `ModelDef.max_output_tokens`. Not the operator's input cap below.
    max_output_tokens: int | None = None
    max_input_tokens: int | None = None
    # What the provider says it can do, shown before importing so the choice is
    # informed — "does this one do tool calling" is the commonest question at
    # exactly this moment (ADR 0031).
    kind: str = "chat"
    input_modalities: list[str] = Field(default_factory=list)
    output_modalities: list[str] = Field(default_factory=list)
    supported_features: list[str] = Field(default_factory=list)
    # Set when the model cannot be imported as-is, with the reason. The commonest
    # is a price quoted in a currency this gateway does not bill in.
    blocked_reason: str | None = None
    #: What the server probe found wrong with this model on a self-hosted
    #: provider (a missing tool-call parser, thinking left inline). Server text.
    warnings: list[str] = Field(default_factory=list)
    # Where the figures above came from: "provider" for the counterparty's own
    # catalogue, "community" for a gap a public price list filled, "hint" for a gap
    # the provider catalogue's own dated price hint filled, None for a model
    # the provider listed and nobody has priced. Shown per row rather than once
    # per import, because a single import can mix all three and "which of these
    # prices did a third party supply" is the question an operator asks before
    # adopting them (ADR 0053).
    price_source: str | None = None
    #: For a "community" price, the public lists ("litellm", "models_dev") that
    #: supplied a figure in it; the higher one counts, so it can be both.
    price_lists: list[Literal["litellm", "models_dev"]] = Field(default_factory=list)


class CatalogueDriftRow(ResponseModel):
    # Carried so the console can link straight to the model. The drift that
    # matters is "we serve this and the provider does not offer it", and the only
    # useful next click is the screen where it can be repointed or deactivated.
    id: uuid.UUID
    name: str
    upstream_model: str
    is_active: bool


class CatalogueDiscoveryResponse(ResponseModel):
    """What the provider offers, against what we serve."""

    provider_url: str
    provider_model_count: int
    # Offered upstream, absent from our catalogue: candidates to adopt.
    available: list[DiscoveredModel]
    #: A self-hosted provider's server as the probe identified it ("llama.cpp
    #: b6123"), and what is wrong with the server as a whole. Empty otherwise.
    server: str | None = None
    warnings: list[str] = Field(default_factory=list)
    # Ours, and still offered upstream.
    catalogued: list[CatalogueDriftRow]
    # Ours, and NO LONGER offered upstream. Drift in the direction that breaks at
    # 3am, so it is reported first-class rather than left to be noticed.
    missing_upstream: list[CatalogueDriftRow]
    unparsable: list[str]


class ManualImportPrice(BaseModel):
    """A price typed by an administrator while importing a model nobody prices.

    The same amounts, the same bounds and the same money-as-string rule as
    `PriceCreateRequest` — the model page's price form — so there is one shape
    for "a rate we will bill at" and not a second, weaker one at the import
    door. Which rates a kind *requires* is decided where the kind is known
    (`routers/admin.py`), not here: the refusal belongs to the item being
    imported, so one bad price cannot lose the rest of the batch.
    """

    input_per_mtok: Money | None = Field(default=None, ge=0)
    output_per_mtok: Money | None = Field(default=None, ge=0)
    # Per page read, for an OCR model, whose real price is here. Same field,
    # same meaning, as on the price row itself.
    per_page: Money | None = Field(default=None, ge=0)
    per_minute: Money | None = Field(default=None, ge=0)
    per_mchar: Money | None = Field(default=None, ge=0)
    per_image: Money | None = Field(default=None, ge=0)
    per_extra_megapixel: Money | None = Field(default=None, ge=0)
    # Optional, as on the price form, which takes them for any kind: empty bills
    # the cached slice of a prompt at the input rate (accounting/cost.py).
    cache_read_per_mtok: Money | None = Field(default=None, ge=0)
    cache_write_per_mtok: Money | None = Field(default=None, ge=0)
    # Defaults to the gateway's billing currency, as on the price form; anything
    # else is refused rather than converted.
    currency: str | None = Field(default=None, min_length=3, max_length=3)


class ModelImportItem(BaseModel):
    upstream_model: str
    # Defaults to the upstream id with any provider prefix stripped.
    name: str | None = Field(default=None, max_length=255)

    _name_is_not_reserved = field_validator("name")(_no_my_prefix)
    # A price supplied at import time, for a model the provider listed and left
    # unpriced. Ignored when the catalogue (or the community fill) has a price:
    # the counterparty's own figure outranks one typed from memory, and the
    # result says so when it happens.
    manual_price: ManualImportPrice | None = None
    # What the administrator says this model is, when discovery guessed wrong
    # (a speech model listed by a server that calls everything a model). Absent
    # means what discovery inferred. It decides which rates a hand-typed price
    # must carry and which route serves the model, exactly as the kind on the
    # model page does.
    kind: str | None = None

    @field_validator("kind")
    @classmethod
    def _kind_is_known(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from gateway.models import ModelKind

        try:
            return ModelKind(value).value
        except ValueError as exc:
            raise ValueError(f"unknown model kind {value!r}") from exc


class ModelImportRequest(BaseModel):
    models: list[ModelImportItem] = Field(min_length=1, max_length=200)


class ModelImportResult(ResponseModel):
    upstream_model: str
    name: str | None
    imported: bool
    priced: bool
    reason: str | None = None
    # As on `DiscoveredModel`, and for the same reason: the price history records
    # what was adopted, and this records who supplied it. A community figure that
    # later proves wrong is then traceable to the import that took it, rather
    # than looking like a hand-typed mistake.
    price_source: str | None = None
    #: What the server probe found wrong with the imported model, if anything.
    warnings: list[str] = Field(default_factory=list)


class ModelProbeProposal(ResponseModel):
    """Values the probe suggests for a model, only where the model has none.

    Never applied by the gateway: the console shows them and the administrator
    confirms with an ordinary model update, so a value an administrator set is
    never overwritten.
    """

    #: Set only when the model has no context window of its own.
    context_window: int | None = None
    #: Another Pystino's re-sync only (the upstream is the authority, so these are
    #: proposed whenever they differ from what the model holds): its other limits
    #: and reasoning settings. Null / empty when unchanged or not reported.
    max_output_tokens: int | None = None
    max_input_tokens: int | None = None
    default_reasoning_effort: str | None = None
    reasoning_efforts: list[str] = Field(default_factory=list)
    #: Features the model lacks and the probe saw working (added, never removed).
    add_features: list[str] = Field(default_factory=list)
    #: Set only when the model has no input modalities of its own.
    input_modalities: list[str] = Field(default_factory=list)


class ModelProbeResponse(ResponseModel):
    """What probing one existing model on a self-hosted server found."""

    server: str | None = None
    warnings: list[str] = Field(default_factory=list)
    #: True: tool calls work. False: the server's parser is missing. Null: unknown.
    tools: bool | None = None
    reasoning: bool | None = None
    #: What the server reports, even where the model's own value differs.
    reported_context_window: int | None = None
    proposal: ModelProbeProposal


class ModelImportResponse(ResponseModel):
    results: list[ModelImportResult]

    @property
    def imported_count(self) -> int:
        return sum(1 for r in self.results if r.imported)


# -- redaction visibility (ADR 0112) ------------------------------------------


class RedactionEventRule(ResponseModel):
    id: uuid.UUID | None = None
    name: str
    owner: Literal["admin", "user"]


class RedactionEventEntity(ResponseModel):
    type: str
    count: int
    mode: str
    rule: RedactionEventRule | None = None
    sources: list[str]


class RoutingTarget(ResponseModel):
    alias: str | None = None
    model: str | None = None
    provider: str | None = None


class RoutingVerdicts(ResponseModel):
    health: bool | None = None
    ids: bool | None = None
    lang: str | None = None
    method: str = "patterns"


class RoutingFilenameMatch(ResponseModel):
    rule_id: uuid.UUID
    pattern_index: int


class RoutingObserved(ResponseModel):
    """What Pystino saw in the request (ADR 0113). Labels and names, never content."""

    target: RoutingTarget = Field(default_factory=RoutingTarget)
    #: The model's own type for a content request: chat, embedding or rerank.
    model_type: str | None = None
    #: Reading only: type and whether it is a scan. `filename` is present only in
    #: the per-response summary, never in the log; the log says which `filename`
    #: condition matched instead.
    filename: str | None = None
    filename_match: RoutingFilenameMatch | None = None
    mime: str | None = None
    filetype: str | None = None
    is_scan: bool | None = None
    verdicts: RoutingVerdicts | None = None


class RoutingRule(ResponseModel):
    id: uuid.UUID | None = None
    name: str
    #: The pipeline the rule is in, and whose it is (``admin`` or ``user``).
    pipeline_id: uuid.UUID | None = None
    pipeline: str | None = None
    owner: str | None = None


class RoutingPipelineRun(ResponseModel):
    """One pipeline that was in scope, and the rule that fired in it."""

    id: uuid.UUID
    name: str
    owner: str
    hop: int = 0
    #: The first rule that matched (kept for older readers); null when none did.
    rule: RoutingRule | None = None
    #: Every rule that matched in this pipeline, in order.
    rules: list[RoutingRule] = Field(default_factory=list)
    #: The level asked for (``block``, ``extract_with``, ``pass``, ``default``), or ``pending``.
    level: str


class RoutingHandled(ResponseModel):
    """What handled it: the reader, why it was not the one asked for, the rule."""

    extractor: str | None = None
    fallback_reason: str | None = None
    reader: str | None = None
    engine: str | None = None
    profile: str = "default"
    #: The rule that set the winning level (the administrator's on a tie).
    routing_rule: RoutingRule | None = None
    #: Names of the policies applied by the pipelines in scope.
    policies: list[str] = Field(default_factory=list)


class RoutingInfo(ResponseModel):
    """The ``routing`` block of a log entry and of the per-response summary."""

    kind: Literal["read", "extract", "embed", "chat"]
    observed: RoutingObserved = Field(default_factory=RoutingObserved)
    handled: RoutingHandled = Field(default_factory=RoutingHandled)
    #: ``default`` (no rule applied), ``rule``, ``rerouted``, ``refused`` or ``blocked``.
    outcome: str = "default"
    #: Why a request was refused, in words (never content).
    reason: str | None = None
    pipelines: list[RoutingPipelineRun] = Field(default_factory=list)
    observed_rules: list[RoutingRule] = Field(default_factory=list)
    degraded: list[str] = Field(default_factory=list)
    fallbacks: list[str] = Field(default_factory=list)


class RedactionEventRow(ResponseModel):
    """One request where redaction hid something (or refused). No values."""

    request_id: str
    created_at: datetime
    user_id: uuid.UUID | None = None
    user_label: str | None = None
    model: str
    provider: str | None = None
    byok: bool
    blocked: bool
    entities: list[RedactionEventEntity]
    #: What Pystino observed and what handled it (ADR 0113); null on rows from
    #: before routing attribution.
    routing: RoutingInfo | None = None
