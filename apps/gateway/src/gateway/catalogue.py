"""The provider catalogue: known providers described in YAML (backlog P4).

Two layers, merged **field by field by provider id**:

1. the *built-in* catalogue, shipped read-only inside the image
   (``gateway/catalogue_data/providers.d/*.yaml``), and
2. an *operator directory*, mounted into the gateway read-only
   (``GATEWAY_PROVIDERS_DIR``, ``/etc/pystino/providers.d`` when unset), whose
   files override built-in fields and may add providers of their own.

**What it is not.** It holds no credential and creates no provider row. A row
(the encrypted key, whether it is active, its grants) is still made by an
administrator in the console; the catalogue supplies what is true of the *kind*
of provider: where it lives, which behaviour plugin speaks to it, which region
it serves from, what it keeps, and dated price hints. ``providers.catalogue_id``
links a row to its entry, and region and retention are read through that link
at request time, so a restart with a corrected file corrects every row at once
and nothing is copied into the database to go stale.

**Strictness.** A bad file stops the gateway at startup (``CatalogueError``),
and the message names the file and the field. Unknown keys are refused, because
a typo (``regoin: eu``) that is quietly ignored is a residency rule that
quietly does not apply. A key that *looks like a secret* is refused outright:
keys stay encrypted in the database, and a catalogue is the sort of file that
gets committed to a repository.

**Merge semantics.** Files in a directory are read in name order and a later
file overrides an earlier one. Within an entry, every scalar is overridden
individually, ``retention`` is merged per sub-field, ``sources`` is replaced as
a whole, as is ``model_list``
(a unit from one layer on a path from another is a wrong price), ``models`` per
model and per field, and ``prices`` per model
and ``effective_from`` date. An explicit ``null`` clears a value; omitting the
key leaves the lower layer's value alone. The merged entry is validated again as
a whole (a name and a plugin are required), and the origin of every field
(built-in or override, and which file) is kept for the console.

There is no live reload: the catalogue is read once at startup.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit

import orjson
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gateway.plugins import registry as plugin_registry
from gateway.plugins.registry import (
    reads_generic_list as reads_generic_list,
)
from gateway.plugins.registry import (
    takes_thinking_field as takes_thinking_field,
)
from gateway.schemas import ReasoningEffortChoice

logger = logging.getLogger(__name__)

#: Where the operator directory is looked for when no setting names one. A
#: missing directory here is normal (nobody mounted one); a missing directory
#: that was *named* is a mistake and stops the gateway.
DEFAULT_OVERRIDE_DIR = Path("/etc/pystino/providers.d")

#: The built-in layer, inside the package so it travels with the image.
BUILTIN_DIR = Path(__file__).parent / "catalogue_data" / "providers.d"

_SUFFIXES = (".yaml", ".yml")

BUILTIN: Final = "builtin"
OVERRIDE: Final = "override"
CONSOLE: Final = "console"
LayerName = Literal["builtin", "override", "console"]
MAX_YAML_BYTES: Final = 256 * 1024

#: Key names refused anywhere in a file. Deliberately broad: a false positive
#: costs a renamed key, a false negative costs a leaked credential.
_SECRET_KEY = re.compile(
    r"(api[_-]?key|apikey|secret|passw|token|credential|authorization|bearer|private[_-]?key|"
    r"access[_-]?key|auth[_-]?header)",
    re.IGNORECASE,
)
#: String values that look like a credential whatever the key is called.
_SECRET_VALUE = re.compile(
    r"^(sk-|sk_|pk_|xox[abprs]-|ghp_|gho_|glpat-|AKIA[0-9A-Z]{12})|^bearer\s+\S+",
    re.IGNORECASE,
)


class CatalogueError(Exception):
    """One or more catalogue files or entries are invalid. The message names each problem."""

    def __init__(self, message: str, *, errors: Sequence[str] | None = None) -> None:
        super().__init__(message)
        self.errors: tuple[str, ...] = (
            tuple(errors)
            if errors is not None
            else tuple(line for line in message.splitlines() if line)
        )


# -- the schema ----------------------------------------------------------------


#: The one key name that matches the pattern above and is a catalogue field:
#: a model's output limit, counted in tokens.
_NOT_SECRET_KEYS: Final = frozenset({"max_output_tokens"})
#: ``models`` and ``prices`` are keyed by the provider's own model names, which may well contain
#: "token"; their values are still scanned.
_MODEL_NAMES_PATH: Final = re.compile(r"providers\[\d+\]\.(models|prices)")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


Money = Annotated[Decimal, Field(strict=False, ge=0, max_digits=20, decimal_places=8)]
Region = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]

#: Region tags that say *how much is known*, not *where*. ``various`` is a
#: router (the answer is the routed upstream's); ``not-published`` is a
#: provider that does not say. Both reach routing as *unknown* (``None``), so a
#: residency rule never mistakes either for a place; ``global`` is a real
#: answer ("anywhere") and is passed through, where it matches no specific tag.
REGION_VARIOUS: Final = "various"
REGION_NOT_PUBLISHED: Final = "not-published"
_NOT_A_PLACE: Final = (REGION_VARIOUS, REGION_NOT_PUBLISHED)

#: What the retention fields amount to. ``published``: the provider states a
#: policy (a field may still be ``null`` where it states nothing). ``various``:
#: a router, retention depends on the upstream. ``not_published``: it does not
#: say. Required of every built-in entry, so none ships blank.
RetentionStatus = Literal["published", "various", "not_published"]
ProviderId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]


class RetentionPatch(_Strict):
    """What the provider keeps of a request, as one layer states it."""

    status: RetentionStatus | None = None
    #: ZDR is in force by default for API traffic (true), or is not (false).
    zero_data_retention: bool | None = None
    #: ZDR can be obtained (by request, by contract, by a setting).
    zero_data_retention_available: bool | None = None
    retention_days: Annotated[int, Field(ge=0, le=36500)] | None = None
    trains_on_customer_data: bool | None = None
    note: Annotated[str, Field(max_length=700)] | None = None
    source_url: Annotated[str, Field(max_length=500)] | None = None


class SourcePatch(_Strict):
    """A primary source for a fact, with the day it was read."""

    url: Annotated[str, Field(min_length=8, max_length=500)]
    retrieved: date
    covers: Annotated[str, Field(max_length=100)] | None = None


class PricePatch(_Strict):
    """A dated price hint for one model, per million tokens (as every provider
    publishes them), or per image or page for the models billed that way."""

    effective_from: date
    input_per_mtok: Money | None = None
    output_per_mtok: Money | None = None
    cache_read_per_mtok: Money | None = None
    cache_write_per_mtok: Money | None = None
    per_image: Money | None = None
    per_page: Money | None = None
    per_minute: Money | None = None
    per_mchar: Money | None = None
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None


#: Where a value sits in one entry of a provider's model list: names and dots.
ListPath = Annotated[str, Field(pattern=r"^[^.]+(\.[^.]+)*$", max_length=200)]
PriceUnit = Literal["million_tokens", "token"]
InputName = Literal["image", "audio", "file"]
ModalityName = Literal["text", "image", "audio", "file"]
FeatureName = Literal["tools", "reasoning", "json_mode"]
#: ``gateway.models.ModelKind`` without ``search``, which no inference provider
#: lists: a search backend's models are its plugin's.
KindName = Literal[
    "chat", "embedding", "image", "ocr", "transcription", "speech", "decision", "rerank"
]
#: ``gateway.protocols.REASONING_FIELDS``, the names redaction screens: moving
#: thinking to any other would carry it past redaction.
ThinkingField = Literal["reasoning_content", "reasoning", "reasoning_text"]
PRICE_FIELDS: Final = ("input_price", "output_price", "cache_read_price", "cache_write_price")


class ListFieldsPatch(_Strict):
    """The paths of ``model_list.fields``."""

    input_price: ListPath | None = None
    output_price: ListPath | None = None
    cache_read_price: ListPath | None = None
    cache_write_price: ListPath | None = None
    context_window: ListPath | None = None
    max_output_tokens: ListPath | None = None
    reasoning_efforts: ListPath | None = None


class ModelListPatch(_Strict):
    """How to read the provider's own model list (ADR 0182)."""

    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None
    #: No default: a price per token read as one per million is wrong by a
    #: million, in the dangerous direction.
    price_per: PriceUnit | None = None
    fields: ListFieldsPatch | None = None
    inputs: dict[InputName, ListPath] | None = None
    features: dict[FeatureName, ListPath] | None = None


class ModelFactsPatch(_Strict):
    """Facts written by hand about one model the provider lists."""

    kind: KindName | None = None
    context_window: Annotated[int, Field(gt=0)] | None = None
    max_output_tokens: Annotated[int, Field(gt=0)] | None = None
    input_modalities: list[ModalityName] | None = None
    features: list[FeatureName] | None = None
    reasoning_efforts: list[ReasoningEffortChoice] | None = None


class EntryPatch(_Strict):
    """One provider as one file states it. Only ``id`` is required: an override
    names what it changes and nothing else."""

    id: ProviderId
    name: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    description: Annotated[str, Field(max_length=500)] | None = None
    plugin: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    base_url: Annotated[str, Field(min_length=1, max_length=500)] | None = None
    #: Prepended to the model names this provider contributes (``providers.prefix``).
    prefix: Annotated[str, Field(max_length=32, pattern=r"^[a-zA-Z0-9._-]*$")] | None = None
    #: What an administrator's own URL looks like, for a self-hosted server that has
    #: no address of its own to pre-fill (``http://host:8000/v1``). Shown as the
    #: field's placeholder; never used as the endpoint.
    base_url_example: Annotated[str, Field(max_length=200)] | None = None
    #: Short per-vendor notes the console shows beside the entry: the server flags
    #: a self-hosted model needs for tools and reasoning, quirks worth knowing.
    notes: list[Annotated[str, Field(min_length=1, max_length=400)]] | None = None
    #: A lower-case tag for where requests are processed: ``eu``, ``us``,
    #: ``eu-west``. Free-form on purpose; a residency rule compares tags.
    region: Region | None = None
    #: Plain words on the region: selectable? an EU option? what is not covered?
    region_note: Annotated[str, Field(max_length=700)] | None = None
    retention: RetentionPatch | None = None
    #: Where the facts above were read (replaced as a whole by an override).
    sources: list[SourcePatch] | None = None
    #: ``{model id as the provider names it: [dated hints]}``.
    prices: dict[str, list[PricePatch]] | None = None
    #: How to read the provider's own model list (replaced as a whole).
    model_list: ModelListPatch | None = None
    #: ``{model id as the provider names it: facts}``; never adds a model.
    models: dict[str, ModelFactsPatch] | None = None
    #: The provider's name in LiteLLM's price file, where it is not the type's.
    price_file_tag: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")] | None = None
    #: The message field the provider reads a model's earlier thinking from.
    thinking_field: ThinkingField | None = None
    #: The provider's id on models.dev, where it is not the type's name.
    models_dev_tag: Annotated[str, Field(pattern=r"^[a-z0-9._-]{1,64}$")] | None = None


class _FileDoc(_Strict):
    providers: list[EntryPatch]


# -- the merged result ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Retention:
    status: RetentionStatus | None = None
    zero_data_retention: bool | None = None
    zero_data_retention_available: bool | None = None
    retention_days: int | None = None
    trains_on_customer_data: bool | None = None
    note: str | None = None
    source_url: str | None = None


@dataclass(frozen=True, slots=True)
class Source:
    url: str
    retrieved: date
    covers: str | None = None


@dataclass(frozen=True, slots=True)
class PriceHint:
    model: str
    effective_from: date
    input_per_mtok: Decimal | None = None
    output_per_mtok: Decimal | None = None
    cache_read_per_mtok: Decimal | None = None
    cache_write_per_mtok: Decimal | None = None
    per_image: Decimal | None = None
    per_page: Decimal | None = None
    per_minute: Decimal | None = None
    per_mchar: Decimal | None = None
    currency: str = "EUR"


@dataclass(frozen=True, slots=True)
class ModelList:
    """``model_list`` as merged: which unit, and which path holds what."""

    currency: str | None = None
    price_per: PriceUnit | None = None
    fields: Mapping[str, str] = field(default_factory=dict)
    inputs: Mapping[str, str] = field(default_factory=dict)
    features: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ModelFacts:
    """What the files say about one model; ``None`` leaves the list's word."""

    kind: str | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_modalities: tuple[str, ...] | None = None
    features: tuple[str, ...] | None = None
    reasoning_efforts: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class Origin:
    """Where a field's value came from: the layer, and the file inside it."""

    layer: LayerName
    file: str


@dataclass(frozen=True, slots=True)
class CatalogueFacts:
    """What a routing rule may know about the provider behind a target.

    The only thing routing reads from the catalogue. ``None`` for a field means
    *unknown*, never "no": a rule that excludes on ``zero_data_retention`` must
    decide for itself what to do with a provider that says nothing.
    """

    catalogue_id: str
    region: str | None = None
    zero_data_retention: bool | None = None
    retention_days: int | None = None
    trains_on_customer_data: bool | None = None


@dataclass(frozen=True, slots=True)
class CatalogueEntry:
    id: str
    name: str
    plugin: str
    base_url: str | None
    description: str | None = None
    prefix: str = ""
    region: str | None = None
    region_note: str | None = None
    base_url_example: str | None = None
    notes: tuple[str, ...] = ()
    retention: Retention = field(default_factory=Retention)
    sources: tuple[Source, ...] = ()
    prices: tuple[PriceHint, ...] = ()
    model_list: ModelList | None = None
    models: Mapping[str, ModelFacts] = field(default_factory=dict)
    price_file_tag: str | None = None
    thinking_field: ThinkingField | None = None
    models_dev_tag: str | None = None
    #: Field path (``name``, ``retention.note``, ``prices.<model>@<date>``) to
    #: where its current value came from.
    origins: Mapping[str, Origin] = field(default_factory=dict)

    @property
    def effective_base_url(self) -> str | None:
        """The entry's URL, else the plugin's own default (Cortecs knows its)."""
        if self.base_url:
            return self.base_url
        try:
            return getattr(plugin_registry.resolve(self.plugin), "default_base_url", None)
        except plugin_registry.UnknownPluginError:  # pragma: no cover - validated at load
            return None

    def facts(self) -> CatalogueFacts:
        return CatalogueFacts(
            catalogue_id=self.id,
            region=None if self.region in _NOT_A_PLACE else self.region,
            zero_data_retention=self.retention.zero_data_retention,
            retention_days=self.retention.retention_days,
            trains_on_customer_data=self.retention.trains_on_customer_data,
        )

    def price_hint_for(self, model: str, today: date) -> PriceHint | None:
        """The latest hint for *model* that is already in force on *today*."""
        dated = [h for h in self.prices if h.model == model and h.effective_from <= today]
        return max(dated, key=lambda h: h.effective_from) if dated else None


@dataclass(frozen=True, slots=True)
class Catalogue:
    entries: Mapping[str, CatalogueEntry]
    #: The directories actually read, for the log line and the console.
    sources: tuple[str, ...] = ()

    def get(self, catalogue_id: str | None) -> CatalogueEntry | None:
        return self.entries.get(catalogue_id) if catalogue_id else None

    def facts_for(self, catalogue_id: str | None) -> CatalogueFacts | None:
        entry = self.get(catalogue_id)
        return entry.facts() if entry else None

    def ordered(self) -> list[CatalogueEntry]:
        return sorted(self.entries.values(), key=lambda e: e.id)


EMPTY = Catalogue(entries={})


# -- reading files -------------------------------------------------------------


def _location(loc: Iterable[Any]) -> str:
    out = ""
    for part in loc:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out or "(file)"


def _scan_secrets(node: Any, path: str, label: str, errors: list[str]) -> None:
    """Refuse anything that looks like a credential, naming where it is."""
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}" if path else str(key)
            # Price fields end in `_per_mtok`, never `token`; the one legitimate
            # near-miss would be a key spelled out in words, which is refused.
            if (
                _SECRET_KEY.search(str(key))
                and str(key) not in _NOT_SECRET_KEYS
                and not _MODEL_NAMES_PATH.fullmatch(path)
            ):
                errors.append(
                    f"{label}: {here}: a field named like a secret is refused. "
                    "Credentials live encrypted in the database, never in the catalogue"
                )
                continue
            _scan_secrets(value, here, label, errors)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _scan_secrets(value, f"{path}[{index}]", label, errors)
    elif isinstance(node, str) and _SECRET_VALUE.search(node.strip()):
        errors.append(
            f"{label}: {path}: the value looks like a credential and is refused. "
            "Credentials live encrypted in the database, never in the catalogue"
        )


def _read_dir(
    directory: Path, layer: Literal["builtin", "override"]
) -> list[tuple[str, EntryPatch]]:
    """Every entry in a directory's YAML files, in file-name order, validated."""
    errors: list[str] = []
    patches: list[tuple[str, EntryPatch]] = []
    files = sorted(p for p in directory.iterdir() if p.is_file() and p.suffix in _SUFFIXES)
    for path in files:
        label = f"{layer} {path.name}"
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError, OSError) as exc:
            errors.append(f"{label}: cannot be read as YAML: {str(exc).splitlines()[0]}")
            continue
        if raw is None:
            continue  # an empty file is a file with nothing to say
        if not isinstance(raw, dict):
            errors.append(f"{label}: (file): must be a mapping with a 'providers' list")
            continue
        before = len(errors)
        _scan_secrets(raw, "", label, errors)
        if len(errors) > before:
            continue
        try:
            doc = _FileDoc.model_validate(raw)
        except ValidationError as exc:
            errors.extend(
                f"{label}: {_location(e['loc'])}: {e['msg']}"
                + (" (unknown key)" if e["type"] == "extra_forbidden" else "")
                for e in exc.errors()
            )
            continue
        seen: set[str] = set()
        for index, patch in enumerate(doc.providers):
            if patch.id in seen:
                errors.append(
                    f"{label}: providers[{index}].id: {patch.id!r} appears twice in this file"
                )
            seen.add(patch.id)
            _check_url(patch.base_url, f"{label}: providers[{index}].base_url", errors)
            for n, src in enumerate(patch.sources or []):
                _check_url(src.url, f"{label}: providers[{index}].sources[{n}].url", errors)
            if patch.retention is not None:
                _check_url(
                    patch.retention.source_url,
                    f"{label}: providers[{index}].retention.source_url",
                    errors,
                )
            patches.append((path.name, patch))
    if errors:
        raise CatalogueError("\n".join(errors))
    return patches


def _check_url(url: str | None, where: str, errors: list[str]) -> None:
    if url is None:
        return
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        errors.append(f"{where}: must be an http(s) URL with a host")
    elif parts.username or parts.password:
        errors.append(f"{where}: must not carry credentials in the URL")


# -- merging -------------------------------------------------------------------

_SCALARS = (
    "name",
    "description",
    "plugin",
    "base_url",
    "base_url_example",
    "notes",
    "prefix",
    "region",
    "region_note",
    "price_file_tag",
    "thinking_field",
    "models_dev_tag",
)


@dataclass(slots=True)
class _Draft:
    scalars: dict[str, Any] = field(default_factory=dict)
    retention: dict[str, Any] = field(default_factory=dict)
    sources: tuple[Source, ...] = ()
    prices: dict[tuple[str, date], dict[str, Any]] = field(default_factory=dict)
    origins: dict[str, Origin] = field(default_factory=dict)
    model_list: ModelListPatch | None = None
    models: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: file names that touched this entry, first definition first.
    files: list[str] = field(default_factory=list)


def _merge(patches: Iterable[tuple[Origin, EntryPatch]]) -> dict[str, _Draft]:
    drafts: dict[str, _Draft] = {}
    for origin, patch in patches:
        draft = drafts.setdefault(patch.id, _Draft())
        draft.files.append(f"{origin.layer} {origin.file}")
        given = patch.model_fields_set
        for name in _SCALARS:
            if name in given:
                draft.scalars[name] = getattr(patch, name)
                draft.origins[name] = origin
        if patch.retention is not None:
            for name in patch.retention.model_fields_set:
                draft.retention[name] = getattr(patch.retention, name)
                draft.origins[f"retention.{name}"] = origin
        if patch.sources is not None:
            draft.sources = tuple(Source(x.url, x.retrieved, x.covers) for x in patch.sources)
            draft.origins["sources"] = origin
        if "model_list" in given:
            draft.model_list = patch.model_list
            draft.origins["model_list"] = origin
        for model, facts in (patch.models or {}).items():
            merged = draft.models.setdefault(model, {})
            for name in facts.model_fields_set:
                merged[name] = getattr(facts, name)
                draft.origins[f"models.{model}.{name}"] = origin
        for model, hints in (patch.prices or {}).items():
            for hint in hints:
                key = (model, hint.effective_from)
                slot = draft.prices.setdefault(key, {})
                for name in hint.model_fields_set - {"effective_from"}:
                    slot[name] = getattr(hint, name)
                draft.origins[f"prices.{model}@{hint.effective_from.isoformat()}"] = origin
    return drafts


def _plugin_or_generic(plugin_name: str | None) -> Any:
    """The plugin, or the generic one for a row whose plugin is not installed,
    which is how serving reads such a row."""
    try:
        return plugin_registry.resolve(plugin_name)
    except plugin_registry.UnknownPluginError:
        return plugin_registry.resolve(None)


def _model_list(
    patch: ModelListPatch | None, plugin: str | None, problems: list[str]
) -> ModelList | None:
    if patch is None:
        return None
    fields = (
        {k: v for k, v in patch.fields.model_dump().items() if v is not None}
        if patch.fields is not None
        else {}
    )
    if (patch.currency is None) != (patch.price_per is None):
        problems.append("model_list: currency and price_per come together; give both or neither")
    priced = [name for name in PRICE_FIELDS if name in fields]
    if priced and (patch.currency is None or patch.price_per is None):
        problems.extend(
            f"model_list.fields.{name}: a price field needs model_list.currency and "
            "model_list.price_per"
            for name in priced
        )
    if plugin in plugin_registry.available() and not reads_generic_list(plugin):
        problems.append(
            f"model_list: the {plugin!r} type reads its own model list and takes no mapping"
        )
    elif plugin_registry.is_self_hosted(plugin) and (patch.currency or patch.price_per or priced):
        problems.append(
            f"model_list: a {plugin!r} server's models are free here, so currency, price_per "
            "and price fields are refused; use `plugin: generic` for a server that charges"
        )
    return ModelList(
        currency=patch.currency,
        price_per=patch.price_per,
        fields=fields,
        inputs={str(k): v for k, v in (patch.inputs or {}).items()},
        features={str(k): v for k, v in (patch.features or {}).items()},
    )


def _model_facts(values: Mapping[str, Any]) -> ModelFacts:
    frozen: dict[str, Any] = {k: tuple(v) if isinstance(v, list) else v for k, v in values.items()}
    return ModelFacts(**frozen)


def _finish(entry_id: str, draft: _Draft, errors: list[str]) -> CatalogueEntry | None:
    """Validate the merged whole; failures name every file that shaped the entry."""
    where = f"provider {entry_id!r} (from {', '.join(dict.fromkeys(draft.files))})"
    problems: list[str] = []
    name = draft.scalars.get("name")
    plugin = draft.scalars.get("plugin")
    if not name:
        problems.append("name: required, and no layer sets it")
    if not plugin:
        problems.append("plugin: required, and no layer sets it")
    elif plugin not in plugin_registry.available():
        problems.append(
            f"plugin: unknown provider plugin {plugin!r}; installed: "
            f"{', '.join(plugin_registry.available())}"
        )
    hints: list[PriceHint] = []
    for (model, effective_from), values in sorted(draft.prices.items()):
        path = f"prices.{model}@{effective_from.isoformat()}"
        units = ("per_image", "per_page", "per_minute", "per_mchar")
        has_unit = any(values.get(k) is not None for k in units)
        if not has_unit and (
            values.get("input_per_mtok") is None or values.get("output_per_mtok") is None
        ):
            problems.append(
                f"{path}: needs input_per_mtok and output_per_mtok "
                "(or per_image / per_page / per_minute / per_mchar)"
            )
            continue
        hints.append(
            PriceHint(
                model=model,
                effective_from=effective_from,
                currency=values.get("currency") or "EUR",
                **{k: v for k, v in values.items() if k != "currency"},
            )
        )
    model_list = _model_list(draft.model_list, plugin, problems)
    if (
        draft.scalars.get("thinking_field")
        and plugin in plugin_registry.available()
        and not takes_thinking_field(plugin)
    ):
        problems.append(f"thinking_field: the {plugin!r} type writes earlier thinking itself")
    if (
        draft.scalars.get("models_dev_tag")
        and plugin in plugin_registry.available()
        and plugin_registry.is_self_hosted(plugin)
    ):
        problems.append(
            f"models_dev_tag: a {plugin!r} server's models are free here, so no prices are fetched"
        )
    if problems or not name or not plugin:
        errors.extend(f"{where}: {p}" for p in problems)
        return None
    base_url = draft.scalars.get("base_url")
    return CatalogueEntry(
        id=entry_id,
        name=name,
        plugin=plugin,
        base_url=base_url.rstrip("/") if base_url else None,
        description=draft.scalars.get("description"),
        prefix=draft.scalars.get("prefix") or "",
        region=draft.scalars.get("region"),
        region_note=draft.scalars.get("region_note"),
        base_url_example=draft.scalars.get("base_url_example"),
        notes=tuple(draft.scalars.get("notes") or ()),
        retention=Retention(**draft.retention),
        sources=draft.sources,
        prices=tuple(hints),
        model_list=model_list,
        models={model: _model_facts(values) for model, values in draft.models.items()},
        price_file_tag=draft.scalars.get("price_file_tag"),
        thinking_field=draft.scalars.get("thinking_field"),
        models_dev_tag=draft.scalars.get("models_dev_tag"),
        origins=dict(draft.origins),
    )


def _validate_patch_urls(patch: EntryPatch, prefix: str, errors: list[str]) -> None:
    _check_url(patch.base_url, f"{prefix}.base_url", errors)
    for n, src in enumerate(patch.sources or []):
        _check_url(src.url, f"{prefix}.sources[{n}].url", errors)
    if patch.retention is not None:
        _check_url(patch.retention.source_url, f"{prefix}.retention.source_url", errors)


def parse_entry_patch_dict(raw: Mapping[str, Any], *, label: str = "console") -> EntryPatch:
    """Validate one JSON-shaped entry patch dict with the exact strictness of YAML files.

    Uses ``model_validate_json`` so ISO date strings (``"2027-01-01"``) are accepted
    while strict typing (e.g. refusing ``"30"`` for ``int`` or ``"true"`` for ``bool``)
    and ``extra="forbid"`` stay enforced.
    """
    if not isinstance(raw, Mapping):
        raise CatalogueError(f"{label}: entry must be a JSON object")
    errors: list[str] = []
    # Wrap in {"providers": [raw]} so _MODEL_NAMES_PATH matches model names
    # containing "token" under `models` and `prices` identically to YAML files.
    _scan_secrets({"providers": [dict(raw)]}, "", label, errors)
    if errors:
        raise CatalogueError("\n".join(errors), errors=errors)
    try:
        patch = EntryPatch.model_validate_json(orjson.dumps(dict(raw)))
    except ValidationError as exc:
        errors = [
            f"{label}: {_location(e['loc'])}: {e['msg']}"
            + (" (unknown key)" if e["type"] == "extra_forbidden" else "")
            for e in exc.errors()
        ]
        raise CatalogueError("\n".join(errors), errors=errors) from exc
    _validate_patch_urls(patch, f"{label}: {patch.id}", errors)
    if errors:
        raise CatalogueError("\n".join(errors), errors=errors)
    return patch


def patch_to_stored_payload(patch: EntryPatch) -> dict[str, Any]:
    """Serialize a validated ``EntryPatch`` for DB storage (excluding ``id``).

    Preserves explicit ``null`` values for fields in ``model_fields_set`` while
    omitting fields the patch did not mention, so lower layers are left untouched.
    """
    dumped = patch.model_dump(mode="json", exclude_unset=True)
    dumped.pop("id", None)
    return dumped


def parse_yaml_entries(yaml_text: str, *, label: str = "yaml") -> list[EntryPatch]:
    """Parse YAML pasted/uploaded in the UI into validated ``EntryPatch`` objects.

    Accepts either a full ``providers.d`` file (``providers: [...]``) or a single
    provider mapping (``id: ...``). Runs the exact same secret scan, strict schema
    validation, duplicate-id check, and URL checks as ``_read_dir``.
    """
    if len(yaml_text.encode("utf-8")) > MAX_YAML_BYTES:
        raise CatalogueError(f"{label}: YAML exceeds maximum size of {MAX_YAML_BYTES // 1024} KiB")
    try:
        raw = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        msg = f"{label}: cannot be read as YAML: {str(exc).splitlines()[0]}"
        raise CatalogueError(msg, errors=[msg]) from exc
    if raw is None:
        msg = f"{label}: YAML is empty"
        raise CatalogueError(msg, errors=[msg])
    if not isinstance(raw, dict):
        msg = (
            f"{label}: (file): must be a mapping with a 'providers' list "
            "(or a single provider entry)"
        )
        raise CatalogueError(msg, errors=[msg])

    # Allow pasting either a full `providers: [...]` document or a single entry mapping.
    doc_raw: dict[str, Any] = raw if "providers" in raw else {"providers": [raw]}

    errors: list[str] = []
    _scan_secrets(doc_raw, "", label, errors)
    if errors:
        raise CatalogueError("\n".join(errors), errors=errors)
    try:
        doc = _FileDoc.model_validate(doc_raw)
    except ValidationError as exc:
        errors = [
            f"{label}: {_location(e['loc'])}: {e['msg']}"
            + (" (unknown key)" if e["type"] == "extra_forbidden" else "")
            for e in exc.errors()
        ]
        raise CatalogueError("\n".join(errors), errors=errors) from exc
    if not doc.providers:
        msg = f"{label}: providers: must contain at least one provider entry"
        raise CatalogueError(msg, errors=[msg])

    seen: set[str] = set()
    patches: list[EntryPatch] = []
    for index, patch in enumerate(doc.providers):
        if patch.id in seen:
            errors.append(
                f"{label}: providers[{index}].id: {patch.id!r} appears twice in this document"
            )
        seen.add(patch.id)
        _validate_patch_urls(patch, f"{label}: providers[{index}]", errors)
        patches.append(patch)
    if errors:
        raise CatalogueError("\n".join(errors), errors=errors)
    return patches


def entry_patch_to_yaml(entry_id: str, payload: Mapping[str, Any]) -> str:
    """Render one entry patch as a clean ``providers.d``-compatible YAML snippet."""
    doc = {"providers": [{"id": entry_id, **dict(payload)}]}
    return str(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))


def entry_to_patch_dict(entry: CatalogueEntry) -> dict[str, Any]:
    """Turn a merged ``CatalogueEntry`` into a full ``EntryPatch``-shaped dict (for YAML export)."""
    out: dict[str, Any] = {"name": entry.name, "plugin": entry.plugin}
    if entry.description is not None:
        out["description"] = entry.description
    if entry.base_url is not None:
        out["base_url"] = entry.base_url
    if entry.prefix:
        out["prefix"] = entry.prefix
    if entry.base_url_example is not None:
        out["base_url_example"] = entry.base_url_example
    if entry.notes:
        out["notes"] = list(entry.notes)
    if entry.region is not None:
        out["region"] = entry.region
    if entry.region_note is not None:
        out["region_note"] = entry.region_note
    ret = {
        k: getattr(entry.retention, k)
        for k in (
            "status",
            "zero_data_retention",
            "zero_data_retention_available",
            "retention_days",
            "trains_on_customer_data",
            "note",
            "source_url",
        )
        if getattr(entry.retention, k) is not None
    }
    if ret:
        out["retention"] = ret
    if entry.sources:
        out["sources"] = [
            {
                "url": s.url,
                "retrieved": s.retrieved.isoformat(),
                **({"covers": s.covers} if s.covers is not None else {}),
            }
            for s in entry.sources
        ]
    if entry.model_list is not None:
        ml: dict[str, Any] = {}
        if entry.model_list.currency is not None:
            ml["currency"] = entry.model_list.currency
        if entry.model_list.price_per is not None:
            ml["price_per"] = entry.model_list.price_per
        if entry.model_list.fields:
            ml["fields"] = dict(entry.model_list.fields)
        if entry.model_list.inputs:
            ml["inputs"] = dict(entry.model_list.inputs)
        if entry.model_list.features:
            ml["features"] = dict(entry.model_list.features)
        out["model_list"] = ml
    if entry.models:
        models_dict: dict[str, dict[str, Any]] = {}
        for model_id, mf in sorted(entry.models.items()):
            item: dict[str, Any] = {}
            if mf.kind is not None:
                item["kind"] = mf.kind
            if mf.context_window is not None:
                item["context_window"] = mf.context_window
            if mf.max_output_tokens is not None:
                item["max_output_tokens"] = mf.max_output_tokens
            if mf.input_modalities is not None:
                item["input_modalities"] = list(mf.input_modalities)
            if mf.features is not None:
                item["features"] = list(mf.features)
            if mf.reasoning_efforts is not None:
                item["reasoning_efforts"] = list(mf.reasoning_efforts)
            if item:
                models_dict[model_id] = item
        if models_dict:
            out["models"] = models_dict
    if entry.prices:
        prices_dict: dict[str, list[dict[str, Any]]] = {}
        for h in entry.prices:
            row: dict[str, Any] = {"effective_from": h.effective_from.isoformat()}
            for rate_key in (
                "input_per_mtok",
                "output_per_mtok",
                "cache_read_per_mtok",
                "cache_write_per_mtok",
                "per_image",
                "per_page",
                "per_minute",
                "per_mchar",
            ):
                val = getattr(h, rate_key)
                if val is not None:
                    row[rate_key] = format(val, "f")
            row["currency"] = h.currency
            prices_dict.setdefault(h.model, []).append(row)
        out["prices"] = prices_dict
    if entry.price_file_tag is not None:
        out["price_file_tag"] = entry.price_file_tag
    if entry.thinking_field is not None:
        out["thinking_field"] = entry.thinking_field
    if entry.models_dev_tag is not None:
        out["models_dev_tag"] = entry.models_dev_tag
    return out


def read_file_layers(
    *, builtin_dir: Path | None = None, override_dir: str | Path | None = None
) -> tuple[
    list[tuple[Origin, EntryPatch]],
    list[tuple[Origin, EntryPatch]],
    tuple[str, ...],
]:
    """Read built-in and operator-directory YAML layers separately."""
    builtin = builtin_dir if builtin_dir is not None else BUILTIN_DIR
    builtin_patches: list[tuple[Origin, EntryPatch]] = []
    override_patches: list[tuple[Origin, EntryPatch]] = []
    sources: list[str] = []

    if builtin.is_dir():
        sources.append(str(builtin))
        builtin_patches = [(Origin(BUILTIN, f), p) for f, p in _read_dir(builtin, BUILTIN)]

    explicit = bool(override_dir)
    directory = Path(override_dir) if override_dir else DEFAULT_OVERRIDE_DIR
    if directory.is_dir():
        sources.append(str(directory))
        override_patches = [(Origin(OVERRIDE, f), p) for f, p in _read_dir(directory, OVERRIDE)]
    elif explicit:
        raise CatalogueError(
            f"GATEWAY_PROVIDERS_DIR: {directory} is not a directory. "
            "Mount it, or unset the setting."
        )

    return builtin_patches, override_patches, tuple(sources)


def merge_patches(
    patches: Iterable[tuple[Origin, EntryPatch]], *, sources: tuple[str, ...] = ()
) -> Catalogue:
    """Merge ordered patches and validate every resulting entry."""
    errors: list[str] = []
    entries: dict[str, CatalogueEntry] = {}
    for entry_id, draft in _merge(patches).items():
        entry = _finish(entry_id, draft, errors)
        if entry is not None:
            entries[entry_id] = entry
    if errors:
        raise CatalogueError("\n".join(errors), errors=errors)
    return Catalogue(entries=entries, sources=sources)


def validate_console_patch(
    base_patches: Iterable[tuple[Origin, EntryPatch]], patch: EntryPatch
) -> CatalogueEntry:
    """Dry-run merging one console patch over base layers for ``patch.id``.

    Raises ``CatalogueError`` naming every field-level or cross-layer problem
    (missing name/plugin on a new id, ``model_list`` on Anthropic, etc.).
    """
    relevant = [pair for pair in base_patches if pair[1].id == patch.id]
    relevant.append((Origin(CONSOLE, patch.id), patch))
    merged = merge_patches(relevant)
    entry = merged.get(patch.id)
    assert entry is not None
    return entry


def load_catalogue(
    *, builtin_dir: Path | None = None, override_dir: str | Path | None = None
) -> Catalogue:
    """Read both layers and merge them, or raise :class:`CatalogueError`.

    ``override_dir`` is the *configured* value: empty or ``None`` means "look
    at the default and use it if it is there"; anything else must exist.
    """
    builtin_patches, override_patches, sources = read_file_layers(
        builtin_dir=builtin_dir, override_dir=override_dir
    )
    catalogue = merge_patches((*builtin_patches, *override_patches), sources=sources)
    logger.info(
        "provider catalogue: %d entries from %s", len(catalogue.entries), ", ".join(sources)
    )
    return catalogue
