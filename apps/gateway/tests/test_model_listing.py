"""A provider's model list rewritten by its catalogue entry (ADR 0182).

The fixtures are trimmed entries of lists read on 2027-01-01, in the shapes the
services send. A wrong answer here is a wrong invoice, so most of these assert
what is billed, and what is left unpriced rather than guessed.
"""

from __future__ import annotations

import copy
import textwrap
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import pytest
from gateway.catalogue import CatalogueEntry, load_catalogue
from gateway.model_listing import RewrittenListing, rewrite_listing
from gateway.models import ModelKind
from gateway.pricing import CataloguePrice, facts_by_id, limits_by_id, parse_catalogue

CHUTES = {
    "object": "list",
    "data": [
        {
            "id": "google/gemma-4-26B-A4B-it-TEE",
            "price": {"input": {"usd": 0.04}, "output": {"usd": 0.146}},
            "pricing": {"prompt": 0.04, "completion": 0.146, "input_cache_read": 0.0108},
            "context_length": 262144,
            "max_output_length": 65536,
            "input_modalities": ["text", "image"],
            "output_modalities": ["text"],
            "supported_features": ["json_mode", "tools", "reasoning"],
        }
    ],
}

CEREBRAS = {
    "object": "list",
    "data": [
        {
            "id": "gpt-oss-120b",
            "pricing": {"prompt": "0.00000035", "completion": "0.00000075"},
            "capabilities": {
                "function_calling": True,
                "vision": False,
                "json_mode": True,
                "reasoning": True,
            },
            "limits": {"max_context_length": 131072, "max_completion_tokens": 40960},
        },
        {
            "id": "inkling-2-small",
            "pricing": {"prompt": "0.00000019", "completion": "0.0000015"},
            "capabilities": {"function_calling": True, "vision": True, "reasoning": True},
            "limits": {"max_context_length": 262144, "max_completion_tokens": 32768},
        },
    ],
}

SAMBANOVA = {
    "object": "list",
    "data": [
        {
            "id": "GLM-5.3",
            "context_length": 1048576,
            "max_completion_tokens": 1048576,
            "pricing": {
                "completion": "0.00000880",
                "input_cache_read": "0.00000014",
                "input_cache_write": "0.00000000",
                "prompt": "0.00000280",
            },
        }
    ],
}

DEEPINFRA = {
    "object": "list",
    "data": [
        {
            "id": "Qwen/Qwen3-VL-30B-A3B-Instruct",
            "metadata": {
                "context_length": 262144,
                "max_tokens": 262144,
                "pricing": {"input_tokens": 0.15, "output_tokens": 0.6},
                "tags": ["chat", "vlm", "vision", "reasoning_effort"],
            },
        },
        {
            "id": "sentence-transformers/clip-ViT-B-32",
            "metadata": {
                "context_length": 77,
                "max_tokens": 77,
                "pricing": {"input_tokens": 0.005},
                "tags": ["embed"],
            },
        },
    ],
}

VENICE = {
    "object": "list",
    "data": [
        {
            "id": "gemini-4-argon",
            "context_length": 1000000,
            "type": "text",
            "model_spec": {
                "pricing": {
                    "input": {"usd": 5, "diem": 5},
                    "cache_input": {"usd": 0.25, "diem": 0.25},
                    "output": {"usd": 25, "diem": 25},
                },
                "maxCompletionTokens": 65536,
                "capabilities": {
                    "supportsAudioInput": True,
                    "supportsFunctionCalling": True,
                    "supportsReasoning": True,
                    "reasoningEffortOptions": ["low", "medium", "high"],
                    "supportsVision": True,
                },
            },
        },
        {
            "id": "venice-uncensored-1-2",
            "context_length": 128000,
            "type": "text",
            "model_spec": {
                "pricing": {"input": {"usd": 0.1}, "output": {"usd": 0.45}},
                "maxCompletionTokens": 8192,
                "capabilities": {"supportsFunctionCalling": True, "supportsVision": False},
            },
        },
    ],
}

NOVITA = {
    "data": [
        {
            "id": "deepseek/deepseek-v4.1-flash-1214",
            "pricing": {
                "prompt": {"price_per_m": 3000, "price_per_m_decimal": "0.3"},
                "completion": {"price_per_m": 12000, "price_per_m_decimal": "1.2"},
                "input_cache_read": {"price_per_m": 60, "price_per_m_decimal": "0.006"},
            },
            "context_size": 1048576,
            "max_output_tokens": 393216,
            "features": ["serverless", "function-calling", "reasoning"],
            "input_modalities": ["text", "image"],
            "output_modalities": ["text"],
        }
    ]
}

OLLAMA = {
    "object": "list",
    "data": [
        {"id": "clef:27b", "object": "model", "owned_by": "ollama"},
        {"id": "mimo-v2.6-flash", "object": "model", "owned_by": "ollama"},
    ],
}


def entry_from(tmp_path: Path, body: str, *, plugin: str = "openai") -> CatalogueEntry:
    directory = tmp_path / "builtin"
    directory.mkdir(exist_ok=True)
    head = f"providers:\n  - id: p\n    name: P\n    plugin: {plugin}\n"
    (directory / "p.yaml").write_text(head + textwrap.indent(textwrap.dedent(body), "    "))
    entry = load_catalogue(builtin_dir=directory, override_dir=None).get("p")
    assert entry is not None
    return entry


def read(listing: RewrittenListing) -> tuple[dict[str, CataloguePrice], list[str]]:
    prices, unpriced = parse_catalogue(listing.payload)
    return {price.model_id: price for price in prices}, unpriced


PER_TOKEN = """
model_list:
  currency: USD
  price_per: token
"""

VENICE_MAP = """
model_list:
  currency: USD
  price_per: million_tokens
  fields:
    input_price: model_spec.pricing.input.usd
    output_price: model_spec.pricing.output.usd
    cache_read_price: model_spec.pricing.cache_input.usd
    context_window: context_length
    max_output_tokens: model_spec.maxCompletionTokens
    reasoning_efforts: model_spec.capabilities.reasoningEffortOptions
  inputs:
    image: model_spec.capabilities.supportsVision
    audio: model_spec.capabilities.supportsAudioInput
  features:
    tools: model_spec.capabilities.supportsFunctionCalling
    reasoning: model_spec.capabilities.supportsReasoning
"""


class TestUnits:
    def test_a_price_per_token_is_billed_per_million(self, tmp_path: Path) -> None:
        prices, unpriced = read(rewrite_listing(CEREBRAS, entry_from(tmp_path, PER_TOKEN)))
        assert unpriced == []
        price = prices["gpt-oss-120b"]
        assert price.input_per_mtok == Decimal("0.35")
        assert price.output_per_mtok == Decimal("0.75")
        assert price.currency == "USD"

    def test_a_price_per_million_is_taken_as_it_is(self, tmp_path: Path) -> None:
        entry = entry_from(tmp_path, "model_list: {currency: USD, price_per: million_tokens}")
        prices, _ = read(rewrite_listing(CHUTES, entry))
        price = prices["google/gemma-4-26B-A4B-it-TEE"]
        assert (price.input_per_mtok, price.output_per_mtok) == (
            Decimal("0.04"),
            Decimal("0.146"),
        )

    def test_known_names_keep_what_the_reader_already_reads(self, tmp_path: Path) -> None:
        # `input_cache_read` is not a name the reader knows, so without `fields`
        # it stays unread, as today.
        prices, _ = read(rewrite_listing(SAMBANOVA, entry_from(tmp_path, PER_TOKEN)))
        price = prices["GLM-5.3"]
        assert price.input_per_mtok == Decimal("2.8")
        assert price.cache_read_per_mtok is None
        assert price.context_window == 1048576

    def test_named_cache_paths_are_converted_too(self, tmp_path: Path) -> None:
        entry = entry_from(
            tmp_path,
            PER_TOKEN
            + """
  fields:
    cache_read_price: pricing.input_cache_read
    cache_write_price: pricing.input_cache_write
""",
        )
        prices, _ = read(rewrite_listing(SAMBANOVA, entry))
        price = prices["GLM-5.3"]
        assert price.cache_read_per_mtok == Decimal("0.14")
        assert price.cache_write_per_mtok == Decimal(0)

    def test_the_lists_own_currency_wins_over_the_files(self, tmp_path: Path) -> None:
        payload = copy.deepcopy(CEREBRAS)
        payload["data"][0]["pricing"]["currency"] = "CHF"  # type: ignore[index]
        prices, _ = read(rewrite_listing(payload, entry_from(tmp_path, PER_TOKEN)))
        assert prices["gpt-oss-120b"].currency == "CHF"

    def test_without_a_mapping_a_per_token_list_is_not_read(self, tmp_path: Path) -> None:
        _, unpriced = read(rewrite_listing(CEREBRAS, entry_from(tmp_path, "region: us")))
        assert unpriced == ["gpt-oss-120b", "inkling-2-small"]


class TestFields:
    def test_paths_inputs_features_and_efforts(self, tmp_path: Path) -> None:
        listing = rewrite_listing(VENICE, entry_from(tmp_path, VENICE_MAP))
        prices, unpriced = read(listing)
        assert unpriced == []
        price = prices["gemini-4-argon"]
        assert (price.input_per_mtok, price.output_per_mtok) == (Decimal(5), Decimal(25))
        assert price.cache_read_per_mtok == Decimal("0.25")
        assert (price.context_window, price.max_output_tokens) == (1000000, 65536)
        assert price.input_modalities == ("audio", "image", "text")
        assert price.supported_features == ("reasoning", "tools")
        assert listing.reasoning_efforts == {"gemini-4-argon": ["low", "medium", "high"]}
        # A model with no cache price is priced, with no cache rate (billed as input).
        plain = prices["venice-uncensored-1-2"]
        assert plain.cache_read_per_mtok is None
        assert plain.input_modalities == ()

    def test_nested_per_million_decimals(self, tmp_path: Path) -> None:
        entry = entry_from(
            tmp_path,
            """
            model_list:
              currency: USD
              price_per: million_tokens
              fields:
                input_price: pricing.prompt.price_per_m_decimal
                output_price: pricing.completion.price_per_m_decimal
                cache_read_price: pricing.input_cache_read.price_per_m_decimal
              features:
                tools: features.function-calling
                reasoning: features.reasoning
            """,
        )
        prices, _ = read(rewrite_listing(NOVITA, entry))
        price = prices["deepseek/deepseek-v4.1-flash-1214"]
        assert (price.input_per_mtok, price.output_per_mtok, price.cache_read_per_mtok) == (
            Decimal("0.3"),
            Decimal("1.2"),
            Decimal("0.006"),
        )
        assert price.supported_features == ("reasoning", "tools")

    def test_a_path_into_a_list_looks_the_rest_up_in_it(self, tmp_path: Path) -> None:
        entry = entry_from(
            tmp_path,
            """
            model_list:
              currency: USD
              price_per: million_tokens
              fields:
                input_price: metadata.pricing.input_tokens
                output_price: metadata.pricing.output_tokens
                context_window: metadata.context_length
              inputs:
                image: metadata.tags.vision
              features:
                reasoning: metadata.tags.reasoning_effort
            """,
        )
        listing = rewrite_listing(DEEPINFRA, entry)
        facts = facts_by_id(listing.payload)
        seeing = facts["Qwen/Qwen3-VL-30B-A3B-Instruct"]
        assert seeing["input_modalities"] == ("image", "text")
        assert seeing["supported_features"] == ("reasoning",)
        assert seeing["context_window"] == 262144
        assert facts["sentence-transformers/clip-ViT-B-32"]["input_modalities"] == ()

    def test_an_input_is_added_to_what_the_list_states(self, tmp_path: Path) -> None:
        entry = entry_from(tmp_path, "model_list: {inputs: {file: supported_features.tools}}")
        facts = facts_by_id(rewrite_listing(CHUTES, entry).payload)
        assert facts["google/gemma-4-26B-A4B-it-TEE"]["input_modalities"] == (
            "file",
            "image",
            "text",
        )

    def test_a_declared_limit_outranks_another_spelling(self, tmp_path: Path) -> None:
        entry = entry_from(tmp_path, "model_list: {fields: {context_window: limits.ctx}}")
        payload = {"data": [{"id": "a", "context_size": 5, "limits": {"ctx": 10}}]}
        assert limits_by_id(rewrite_listing(payload, entry).payload) == {"a": (10, None)}
        # Only limits named: prices are read as today.
        assert (
            rewrite_listing(CHUTES, entry).payload["data"][0]["pricing"]
            == (CHUTES["data"][0]["pricing"])
        )

    def test_the_payload_given_is_not_changed(self, tmp_path: Path) -> None:
        before = copy.deepcopy(VENICE)
        rewrite_listing(VENICE, entry_from(tmp_path, VENICE_MAP))
        assert before == VENICE


class TestUnpricedRatherThanGuessed:
    MAP = """
    model_list:
      currency: USD
      price_per: million_tokens
      fields:
        input_price: cost.in
        output_price: cost.out
        cache_read_price: cost.cache
    """

    @pytest.mark.parametrize(
        "cost",
        [
            {},
            {"in": 1},
            {"out": 1},
            {"in": -1, "out": 1},
            {"in": 1, "out": -1},
            {"in": "NaN", "out": 1},
            {"in": float("nan"), "out": 1},
            {"in": float("inf"), "out": 1},
            {"in": "free", "out": 1},
            {"in": True, "out": 1},
            {"in": 1, "out": 1, "cache": "n/a"},
        ],
    )
    def test_a_bad_declared_price_is_never_replaced_by_a_known_key(
        self, tmp_path: Path, cost: dict[str, Any]
    ) -> None:
        # Every other place the reader looks holds a price; none may be taken.
        model = {
            "id": "a",
            "cost": cost,
            "currency": "USD",
            "pricing": {"input": 9, "output": 9, "ocr_cost": 9},
        }
        prices, unpriced = read(rewrite_listing({"data": [model]}, entry_from(tmp_path, self.MAP)))
        assert prices == {}
        assert unpriced == ["a"]

    def test_a_bad_known_price_is_unpriced_and_does_not_raise(self, tmp_path: Path) -> None:
        payload = {"data": [{"id": "a", "pricing": {"prompt": "NaN", "completion": "1"}}]}
        entry = entry_from(tmp_path, PER_TOKEN)
        assert read(rewrite_listing(payload, entry))[1] == ["a"]
        # The generic reader alone used to raise on a NaN.
        raw = {"data": [{"id": "a", "pricing": {"input": "NaN", "output": 1, "currency": "EUR"}}]}
        assert parse_catalogue(raw) == ([], ["a"])


class TestEmbeddingWithoutAnOutputPrice:
    MAP = """
    model_list:
      currency: USD
      price_per: million_tokens
      fields:
        input_price: metadata.pricing.input_tokens
        output_price: metadata.pricing.output_tokens
    """
    CLIP = "sentence-transformers/clip-ViT-B-32"

    def test_unpriced_when_nothing_says_what_it_is(self, tmp_path: Path) -> None:
        _, unpriced = read(rewrite_listing(DEEPINFRA, entry_from(tmp_path, self.MAP)))
        assert unpriced == [self.CLIP]

    def test_a_name_is_not_a_statement(self, tmp_path: Path) -> None:
        payload = {"data": [{"id": "big-embed", "metadata": {"pricing": {"input_tokens": 1}}}]}
        assert read(rewrite_listing(payload, entry_from(tmp_path, self.MAP)))[0] == {}

    @pytest.mark.parametrize("kind", ["embedding", "rerank"])
    def test_output_is_zero_when_models_says_the_kind(self, tmp_path: Path, kind: str) -> None:
        entry = entry_from(tmp_path, self.MAP + f'models: {{"{self.CLIP}": {{kind: {kind}}}}}')
        prices, _ = read(rewrite_listing(DEEPINFRA, entry))
        price = prices[self.CLIP]
        assert price.kind is ModelKind(kind)
        assert (price.input_per_mtok, price.output_per_mtok) == (Decimal("0.005"), Decimal(0))

    def test_output_is_zero_when_the_list_says_the_kind(self, tmp_path: Path) -> None:
        payload = {
            "data": [
                {
                    "id": "v",
                    "output_modalities": ["embeddings"],
                    "metadata": {"pricing": {"input_tokens": 1}},
                }
            ]
        }
        prices, _ = read(rewrite_listing(payload, entry_from(tmp_path, self.MAP)))
        assert prices["v"].output_per_mtok == Decimal(0)


class TestModels:
    HAND = """
    models:
      "clef:27b":
        kind: chat
        context_window: 262144
        max_output_tokens: 65536
        input_modalities: [text, image]
        features: [tools, reasoning]
        reasoning_efforts: [low, medium, high]
      "not-listed":
        context_window: 1
    """

    def test_facts_are_written_and_no_model_is_added(self, tmp_path: Path) -> None:
        listing = rewrite_listing(OLLAMA, entry_from(tmp_path, self.HAND))
        facts = facts_by_id(listing.payload)
        assert set(facts) == {"clef:27b", "mimo-v2.6-flash"}
        clef = facts["clef:27b"]
        assert clef["kind"] is ModelKind.CHAT
        assert (clef["context_window"], clef["max_output_tokens"]) == (262144, 65536)
        assert clef["input_modalities"] == ("image", "text")
        assert clef["supported_features"] == ("reasoning", "tools")
        assert listing.reasoning_efforts == {"clef:27b": ["low", "medium", "high"]}

    def test_a_written_fact_replaces_the_lists(self, tmp_path: Path) -> None:
        entry = entry_from(
            tmp_path,
            'models: {"google/gemma-4-26B-A4B-it-TEE": '
            "{context_window: 1000, features: [], input_modalities: [text]}}",
        )
        facts = facts_by_id(rewrite_listing(CHUTES, entry).payload)
        gemma = facts["google/gemma-4-26B-A4B-it-TEE"]
        assert gemma["context_window"] == 1000
        assert gemma["supported_features"] == ()
        assert gemma["input_modalities"] == ("text",)

    @pytest.mark.parametrize(
        "kind",
        ["chat", "embedding", "image", "ocr", "transcription", "speech", "decision", "rerank"],
    )
    def test_every_kind_is_read_back(self, tmp_path: Path, kind: str) -> None:
        entry = entry_from(tmp_path, f"models: {{embed-thing: {{kind: {kind}}}}}")
        payload = {"data": [{"id": "embed-thing", "task": "text-generation", "tags": ["ocr"]}]}
        facts = facts_by_id(rewrite_listing(payload, entry).payload)
        assert facts["embed-thing"]["kind"] is ModelKind(kind)
        assert facts["embed-thing"]["output_modalities"]

    def test_model_list_can_be_left_out_and_models_kept(self, tmp_path: Path) -> None:
        entry = entry_from(tmp_path, PER_TOKEN + "models: {gpt-oss-120b: {context_window: 7}}")
        listing = rewrite_listing(CEREBRAS, entry, model_list=False)
        assert read(listing)[0] == {}
        assert limits_by_id(listing.payload)["gpt-oss-120b"] == (7, None)


class TestPerUnitRatesWithoutACurrencyOfTheList:
    """Token rates of 0 beside a real image, page or audio rate: the file's
    currency describes token prices only, so the model is unpriced, never free."""

    ENTRY = "model_list: {currency: USD, price_per: million_tokens}"

    @pytest.mark.parametrize(
        "rate", ["output_cost_per_image", "ocr_cost", "audio_cost", "per_minute"]
    )
    @pytest.mark.parametrize("tokens", [{"input_token": 0, "output_token": 0}, {}])
    def test_unpriced(self, tmp_path: Path, rate: str, tokens: dict[str, int]) -> None:
        payload = {"data": [{"id": "a", "pricing": {**tokens, rate: 0.04}}]}
        assert read(rewrite_listing(payload, entry_from(tmp_path, self.ENTRY))) == ({}, ["a"])

    def test_a_unit_rate_beside_a_mapped_price_counts(self, tmp_path: Path) -> None:
        entry = entry_from(
            tmp_path,
            "model_list: {currency: USD, price_per: million_tokens,"
            " fields: {input_price: m.p.i, output_price: m.p.o}}",
        )
        payload = {"data": [{"id": "a", "m": {"p": {"i": 0, "o": 0, "ocr_cost": 4}}}]}
        assert read(rewrite_listing(payload, entry)) == ({}, ["a"])

    def test_real_token_rates_are_still_read(self, tmp_path: Path) -> None:
        payload = {"data": [{"id": "a", "pricing": {"input": 1, "output": 2, "audio_cost": 0.1}}]}
        prices, _ = read(rewrite_listing(payload, entry_from(tmp_path, self.ENTRY)))
        assert prices["a"].input_per_mtok == Decimal(1)


class TestMagnitude:
    """A number no price or limit can be is unreadable, and costs nothing to refuse."""

    ENTRY = """
    model_list:
      currency: USD
      price_per: token
      fields:
        input_price: p.i
        output_price: p.o
        context_window: ctx
    """

    @pytest.mark.parametrize(
        "huge", ["1e400000", "1e999998", "1e-999999", "0e999999999", "0e-999999999", 1e30]
    )
    def test_price_and_limit(self, tmp_path: Path, huge: Any) -> None:
        entry = entry_from(tmp_path, self.ENTRY)
        payload = {"data": [{"id": "a", "p": {"i": huge, "o": 1}, "ctx": huge}]}
        listing = rewrite_listing(payload, entry)
        prices, unpriced = read(listing)
        if str(huge).startswith("0e"):
            # Zero written oddly is still zero.
            assert prices["a"].input_per_mtok == 0
            assert len(listing.payload["data"][0]["pricing"]["input"]) < 10
        else:
            assert (prices, unpriced) == ({}, ["a"])
        assert limits_by_id(listing.payload)["a"] == (None, None)

    def test_a_rate_the_ledger_cannot_hold_after_scaling(self, tmp_path: Path) -> None:
        payload = {"data": [{"id": "a", "p": {"i": "1e7", "o": 1}}]}
        assert read(rewrite_listing(payload, entry_from(tmp_path, self.ENTRY)))[1] == ["a"]


class TestCurrencyBesideTheMappedPrice:
    ENTRY = """
    model_list:
      currency: USD
      price_per: million_tokens
      fields:
        input_price: cost.in.amount
        output_price: cost.out.amount
    """

    def _read(self, tmp_path: Path, into: dict[str, Any], out: dict[str, Any]) -> Any:
        payload = {"data": [{"id": "a", "cost": {"in": into, "out": out}}]}
        return read(rewrite_listing(payload, entry_from(tmp_path, self.ENTRY)))

    @pytest.mark.parametrize(("into", "out"), [("cny", "CNY"), ("CNY", None), (None, "CNY")])
    def test_it_wins_over_the_files(
        self, tmp_path: Path, into: str | None, out: str | None
    ) -> None:
        prices, _ = self._read(
            tmp_path,
            {"amount": 1, **({"currency": into} if into else {})},
            {"amount": 2, **({"currency": out} if out else {})},
        )
        assert prices["a"].currency == "CNY"

    def test_two_that_disagree_leave_it_unpriced(self, tmp_path: Path) -> None:
        assert self._read(
            tmp_path, {"amount": 1, "currency": "CNY"}, {"amount": 2, "currency": "EUR"}
        ) == ({}, ["a"])


def test_no_efforts_written_by_hand_replaces_the_lists(tmp_path: Path) -> None:
    entry = entry_from(
        tmp_path,
        "model_list: {fields: {reasoning_efforts: efforts}}\nmodels: {a: {reasoning_efforts: []}}",
    )
    payload = {"data": [{"id": "a", "efforts": ["low"]}, {"id": "b", "efforts": ["low"]}]}
    assert rewrite_listing(payload, entry).reasoning_efforts == {"a": [], "b": ["low"]}


class TestZeroTokenRates:
    """Token rates of 0 are a price only beside a unit rate that is really read.
    Looking for unit rates the reader does not take misses some, and then a paid
    model imports as free."""

    PER_MTOK = "model_list: {{currency: USD, price_per: million_tokens, fields: {{{}}}}}"

    @pytest.mark.parametrize(
        ("fields", "model"),
        [
            (
                "input_price: m.p.i, output_price: m.p.o",
                {"currency": "USD", "m": {"p": {"i": 0, "o": 0, "ocr_cost": 4}}},
            ),
            (
                "input_price: m.i, output_price: m.o",
                {"pricing": {"currency": "USD"}, "m": {"i": 0, "o": 0, "ocr_cost": 4}},
            ),
            (
                "input_price: m.in.v, output_price: m.out.v",
                {"m": {"in": {"v": 0}, "out": {"v": 0}, "ocr_cost": 4}},
            ),
            (
                "input_price: pricing.input, output_price: pricing.output,"
                " cache_read_price: pricing.cr",
                {"pricing": {"input": 0, "output": 0, "cr": 0.1, "ocr_cost": 4}},
            ),
        ],
        ids=["top currency", "pricing currency", "one level up", "a cache rate"],
    )
    def test_unpriced(self, tmp_path: Path, fields: str, model: dict[str, Any]) -> None:
        entry = entry_from(tmp_path, self.PER_MTOK.format(fields))
        payload = {"data": [{"id": "a", "tags": ["ocr"], **model}]}
        assert read(rewrite_listing(payload, entry)) == ({}, ["a"])

    def test_a_unit_rate_in_the_lists_own_currency_is_the_price(self, tmp_path: Path) -> None:
        entry = entry_from(tmp_path, self.PER_MTOK.format(""))
        rates = {"currency": "EUR", "input_token": 0, "output_token": 0, "ocr_cost": 4}
        payload = {"data": [{"id": "a", "tags": ["ocr"], "pricing": rates}]}
        prices, _ = read(rewrite_listing(payload, entry))
        assert (prices["a"].per_page, prices["a"].currency) == (Decimal("0.004"), "EUR")


class TestEveryCurrencyStated:
    @pytest.mark.parametrize(
        ("fields", "model"),
        [
            (
                "input_price: c.i, output_price: c.o",
                {
                    "pricing": {"currency": "EUR", "input": 1, "output": 1},
                    "c": {"i": 1, "o": 2, "currency": "CNY"},
                },
            ),
            (
                "input_price: c.i",
                {"pricing": {"currency": "EUR", "output": 10}, "c": {"i": 1, "currency": "CNY"}},
            ),
            (
                "input_price: c.i, output_price: c.o, cache_read_price: d.r",
                {"c": {"i": 1, "o": 2, "currency": "CNY"}, "d": {"r": 1, "currency": "EUR"}},
            ),
        ],
        ids=["beside and pricing", "one side mapped", "a cache parent"],
    )
    def test_two_of_them_leave_it_unpriced(
        self, tmp_path: Path, fields: str, model: dict[str, Any]
    ) -> None:
        entry = entry_from(tmp_path, TestZeroTokenRates.PER_MTOK.format(fields))
        assert read(rewrite_listing({"data": [{"id": "a", **model}]}, entry)) == ({}, ["a"])


class TestOnlyTheUnitThatBillsTheKind:
    """A rate in a unit the model's route never meters bills nothing, so it must
    not turn token rates of 0 into a price."""

    ENTRY = "model_list: {currency: USD, price_per: million_tokens}"

    def _read(self, tmp_path: Path, extra: dict[str, Any], rate: str) -> Any:
        rates = {"currency": "EUR", "input_token": 0, "output_token": 0, rate: 4}
        payload = {"data": [{"id": "a", **extra, "pricing": rates}]}
        return read(rewrite_listing(payload, entry_from(tmp_path, self.ENTRY)))

    OCR: ClassVar[dict[str, Any]] = {"tags": ["ocr"]}
    STT: ClassVar[dict[str, Any]] = {"tags": ["stt"]}
    TTS: ClassVar[dict[str, Any]] = {"tags": ["tts"]}
    IMAGE: ClassVar[dict[str, Any]] = {"output_modalities": ["image"]}

    @pytest.mark.parametrize(
        ("extra", "rate"),
        [
            ({}, "output_cost_per_image"),
            ({}, "audio_cost"),
            ({}, "per_mchar"),
            (OCR, "output_cost_per_image"),
            (IMAGE, "output_cost_per_additional_megapixel"),
            (IMAGE, "ocr_cost"),
            (STT, "ocr_cost"),
            (TTS, "per_minute"),
        ],
    )
    def test_another_unit_leaves_it_unpriced(
        self, tmp_path: Path, extra: dict[str, Any], rate: str
    ) -> None:
        assert self._read(tmp_path, extra, rate) == ({}, ["a"])

    @pytest.mark.parametrize(
        ("extra", "rate"),
        [
            (OCR, "ocr_cost"),
            (STT, "per_minute"),
            (STT, "audio_cost"),
            (IMAGE, "output_cost_per_image"),
            (TTS, "per_mchar"),
        ],
    )
    def test_its_own_unit_is_the_price(
        self, tmp_path: Path, extra: dict[str, Any], rate: str
    ) -> None:
        prices, unpriced = self._read(tmp_path, extra, rate)
        assert unpriced == [] and list(prices) == ["a"]
