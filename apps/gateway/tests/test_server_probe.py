"""The self-hosted server probe: parsing from recorded shapes, and the requests.

The fixtures are the shapes each server documents or its code produces (vLLM's
``/version`` and ``max_model_len``, SGLang's ``/server_info`` and ``ModelCard``,
llama.cpp's ``/props``), so a change to a server's answer shows up here as a
failing parse and not as a silent loss of the probe.
"""

from __future__ import annotations

import json

import httpx
import pytest
from gateway import server_probe as sp
from gateway.models import ApiSurface
from gateway.plugins.selfhosted import SglangPlugin

VLLM_MODELS = {
    "object": "list",
    "data": [
        {
            "id": "Qwen/Qwen2.5-7B-Instruct",
            "object": "model",
            "owned_by": "vllm",
            "max_model_len": 32768,
        }
    ],
}
SGLANG_MODELS = {
    "object": "list",
    "data": [
        {
            "id": "deepseek-ai/DeepSeek-V4-Flash",
            "object": "model",
            "owned_by": "sglang",
            "max_model_len": 131072,
        }
    ],
}
LLAMACPP_MODELS = {
    "object": "list",
    "data": [
        {"id": "qwen2.5-0.5b-instruct-q4_k_m.gguf", "object": "model", "owned_by": "llamacpp"}
    ],
}
OLLAMA_MODELS = {
    "object": "list",
    "data": [{"id": "llama3.2:latest", "object": "model", "owned_by": "library"}],
}
OLLAMA_SHOW_VISION_TOOLS = {
    "model_info": {
        "general.architecture": "qwen3",
        "qwen3.context_length": 40960,
        "clip.vision.context_length": 1024,
    },
    "capabilities": ["completion", "vision", "tools", "thinking"],
}
OLLAMA_SHOW_NUM_CTX = {
    "parameters": (
        "temperature                    0.6\n"
        "num_ctx                        16384\n"
        'stop                           "<|im_end|>"'
    ),
    "model_info": {
        "general.architecture": "llama",
        "llama.context_length": 131072,
    },
    "capabilities": ["completion", "tools"],
}
OLLAMA_SHOW_EMBED = {
    "model_info": {
        "general.architecture": "bert",
        "bert.context_length": 8192,
    },
    "capabilities": ["embedding"],
}
OLLAMA_SHOW_LEGACY = {
    "model_info": {
        "general.architecture": "llama",
        "llama.context_length": 8192,
    },
}
LLAMACPP_PROPS = {
    "default_generation_settings": {"id": 0, "n_ctx": 2048, "temperature": 0.8},
    "total_slots": 2,
    "model_path": "/models/qwen2.5-0.5b-instruct-q4_k_m.gguf",
    "build_info": "b6123-1a2b3c4",
}

TOOL_CALLS = {
    "choices": [
        {
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'},
                    }
                ],
            },
            "finish_reason": "tool_calls",
        }
    ]
}


def answer(content: str, **extra: object) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content, **extra}}]}


class TestIdentity:
    def test_vllm(self) -> None:
        identity = sp.parse_identity(sp.VLLM, {"version": "0.10.1"})
        assert identity is not None
        assert identity.label == "vLLM 0.10.1"

    def test_sglang(self) -> None:
        identity = sp.parse_identity(sp.SGLANG, {"model_path": "x", "version": "0.5.3"})
        assert identity is not None and identity.label == "SGLang 0.5.3"

    def test_llamacpp_reports_the_context_of_one_slot(self) -> None:
        identity = sp.parse_identity(sp.LLAMACPP, LLAMACPP_PROPS)
        assert identity is not None
        assert identity.context_window == 2048
        assert identity.slots == 2
        assert identity.label == "llama.cpp b6123-1a2b3c4"

    def test_ollama(self) -> None:
        identity = sp.parse_identity(sp.OLLAMA, {"version": "0.6.5"})
        assert identity is not None
        assert identity.label == "Ollama 0.6.5"
        assert sp.parse_identity(sp.OLLAMA, {"version": "  "}) is None

    @pytest.mark.parametrize("flavour", sp.FLAVOURS)
    @pytest.mark.parametrize("body", [None, [], "text", {"unrelated": 1}])
    def test_an_unrecognised_answer_identifies_nothing(self, flavour: str, body: object) -> None:
        assert sp.parse_identity(flavour, body) is None

    @pytest.mark.parametrize(
        ("payload", "flavour"),
        [
            (VLLM_MODELS, sp.VLLM),
            (SGLANG_MODELS, sp.SGLANG),
            (LLAMACPP_MODELS, sp.LLAMACPP),
            (OLLAMA_MODELS, sp.OLLAMA),
            ({"data": [{"id": "custom", "owned_by": "ollama"}]}, sp.OLLAMA),
            ({"data": [{"id": "x", "owned_by": "someone"}]}, None),
            (None, None),
        ],
    )
    def test_the_models_listing_is_the_fallback_identity(
        self, payload: object, flavour: str | None
    ) -> None:
        assert sp.flavour_from_models(payload) == flavour

    def test_context_window_from_max_model_len(self) -> None:
        assert sp.context_from_models(VLLM_MODELS, "Qwen/Qwen2.5-7B-Instruct") == 32768
        assert sp.context_from_models(SGLANG_MODELS, "deepseek-ai/DeepSeek-V4-Flash") == 131072
        assert sp.context_from_models(VLLM_MODELS, "another") is None

    @pytest.mark.parametrize(
        ("base", "root"),
        [
            ("http://host:8000/v1", "http://host:8000"),
            ("http://host:8000/v1/", "http://host:8000"),
            ("http://host:8000", "http://host:8000"),
            ("https://h/prefix/v1", "https://h/prefix"),
        ],
    )
    def test_root_url(self, base: str, root: str) -> None:
        assert sp.root_url(base) == root


class TestToolAnalysis:
    def test_proper_tool_calls_mean_tools_are_supported(self) -> None:
        found = sp.analyse_tool_response(sp.VLLM, 200, TOOL_CALLS)
        assert found.tools is True
        assert found.supported_features == ("tools",)
        assert found.warnings == ()

    @pytest.mark.parametrize(
        ("flavour", "content", "flag"),
        [
            (sp.VLLM, '<tool_call>\n{"name": "get_weather"}\n</tool_call>', "e.g. hermes"),
            (sp.SGLANG, '<tool_call>\n{"name": "get_weather"}\n</tool_call>', "e.g. qwen25"),
            (sp.SGLANG, "<｜DSML｜tool_calls>...", "--tool-call-parser deepseekv4"),  # noqa: RUF001
            (sp.VLLM, "<|tool_call_begin|>functions.get_weather:0", "e.g. kimi_k2"),
            (sp.VLLM, '[TOOL_CALLS][{"name": "get_weather"}]', "e.g. mistral"),
            (sp.LLAMACPP, '<tool_call>{"name": "get_weather"}</tool_call>', "--jinja"),
        ],
    )
    def test_markup_in_the_answer_means_the_servers_parser_is_missing(
        self, flavour: str, content: str, flag: str
    ) -> None:
        found = sp.analyse_tool_response(flavour, 200, answer(content))
        assert found.tools is False
        assert found.supported_features == ()
        (warning,) = found.warnings
        assert "parser is missing" in warning and flag in warning

    def test_vllm_refuses_auto_tool_choice_without_its_flags(self) -> None:
        body = {
            "object": "error",
            "message": '"auto" tool choice requires --enable-auto-tool-choice and '
            "--tool-call-parser to be set",
            "code": 400,
        }
        found = sp.analyse_tool_response(sp.VLLM, 400, body)
        assert found.tools is False
        assert "--enable-auto-tool-choice --tool-call-parser" in found.warnings[0]

    def test_llamacpp_without_jinja_refuses_tools(self) -> None:
        body = {"error": {"code": 500, "message": "tools param requires --jinja flag"}}
        found = sp.analyse_tool_response(sp.LLAMACPP, 500, body)
        assert found.tools is False
        assert "--jinja" in found.warnings[0]

    @pytest.mark.parametrize(
        ("status", "body"),
        [(200, answer("It is sunny in Paris.")), (500, {"error": {"message": "boom"}}), (200, {})],
    )
    def test_neither_is_unknown_and_claims_nothing(self, status: int, body: dict) -> None:
        found = sp.analyse_tool_response(sp.VLLM, status, body)
        assert found.tools is None
        assert found.warnings == ()

    def test_a_reasoning_field_is_noticed_for_free(self) -> None:
        for key in ("reasoning_content", "reasoning"):
            found = sp.analyse_tool_response(
                sp.SGLANG,
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                key: "Let me think.",
                                **TOOL_CALLS["choices"][0]["message"],
                            }
                        }
                    ]
                },
            )
            assert found.reasoning is True
            assert found.supported_features == ("tools", "reasoning")

    def test_inline_thinking_is_reasoning_the_server_did_not_separate(self) -> None:
        found = sp.analyse_tool_response(sp.VLLM, 200, answer("<think>hmm</think>Paris"))
        assert found.reasoning is True
        assert "--reasoning-parser" in found.warnings[0]

    def test_ollama_warnings_do_not_suggest_other_servers_cli_flags(self) -> None:
        refused = sp.analyse_tool_response(
            sp.OLLAMA, 400, {"error": {"message": "tool choice not supported"}}
        )
        assert refused.tools is False
        assert "--" not in refused.warnings[0]
        markup = sp.analyse_tool_response(
            sp.OLLAMA, 200, answer("<think>hi</think><tool_call>{}</tool_call>")
        )
        assert markup.tools is False
        assert markup.reasoning is True
        assert all("--" not in w for w in markup.warnings)


class TestOllamaShow:
    def test_extracts_capabilities_and_architecture_context(self) -> None:
        info = sp.parse_ollama_show(OLLAMA_SHOW_VISION_TOOLS)
        assert info.context_window == 40960
        assert info.is_embedding is False
        assert info.tools is True
        assert info.reasoning is True
        assert info.vision is True
        assert info.input_modalities == ("text", "image")

        probe = sp.analyse_ollama_show(OLLAMA_SHOW_VISION_TOOLS)
        assert probe.context_window == 40960
        assert probe.tools is True
        assert probe.reasoning is True
        assert probe.input_modalities == ("text", "image")
        assert probe.supported_features == ("tools", "reasoning")
        assert probe.warnings == ()

    def test_num_ctx_parameter_overrides_architecture_context(self) -> None:
        info = sp.parse_ollama_show(OLLAMA_SHOW_NUM_CTX)
        assert info.context_window == 16384
        assert info.tools is True
        assert info.reasoning is None
        assert info.input_modalities == ("text",)

    def test_fallback_context_key_ignores_nested_vision_context(self) -> None:
        info = sp.parse_ollama_show(
            {
                "model_info": {
                    "clip.vision.context_length": 512,
                    "gemma3.context_length": 131072,
                },
                "capabilities": ["completion"],
            }
        )
        assert info.context_window == 131072
        assert info.tools is None
        assert info.vision is False
        assert info.input_modalities == ("text",)

    def test_embedding_only_model_is_identified(self) -> None:
        info = sp.parse_ollama_show(OLLAMA_SHOW_EMBED)
        assert info.is_embedding is True
        assert info.context_window == 8192

    def test_older_ollama_without_capabilities_keeps_context_and_warns(self) -> None:
        probe = sp.analyse_ollama_show(OLLAMA_SHOW_LEGACY)
        assert probe.context_window == 8192
        assert probe.tools is None
        assert probe.reasoning is None
        assert probe.input_modalities == ("text",)
        assert len(probe.warnings) == 1
        assert "0.6.4" in probe.warnings[0]

    def test_non_dict_yields_unknown_probe(self) -> None:
        probe = sp.analyse_ollama_show(None)
        assert probe.input_modalities == ()
        assert probe.warnings

    def test_the_request_is_one_small_non_streaming_call(self) -> None:
        request = sp.tool_request("m")
        assert request["stream"] is False
        assert request["max_tokens"] <= 128
        assert request["tools"][0]["function"]["name"] == "get_weather"
        assert "tool_choice" not in request  # "auto" is what exposes a missing parser


class Server:
    """A fake self-hosted server, answering by path; records what was asked."""

    def __init__(self, routes: dict[tuple[str, str], tuple[int, object]]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def client(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            status, body = self.routes.get((request.method, request.url.path), (404, {}))
            return httpx.Response(status, json=body)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def paths(self) -> list[str]:
        return [f"{r.method} {r.url.path}" for r in self.requests]


class TestProbeServer:
    async def test_llamacpp_window_per_slot_and_tools(self) -> None:
        server = Server(
            {
                ("GET", "/props"): (200, LLAMACPP_PROPS),
                ("POST", "/v1/chat/completions"): (200, TOOL_CALLS),
            }
        )
        probe = await sp.probe_server(
            server.client(),
            base_url="http://h:8080/v1",
            api_key=None,
            flavour=sp.LLAMACPP,
            model_ids=["m"],
        )
        assert probe.server == "llama.cpp b6123-1a2b3c4"
        found = probe.models["m"]
        assert found.context_window == 2048
        assert found.tools is True
        assert found.input_modalities == ("text",)
        # Few requests: one identity, one generation.
        assert server.paths() == ["GET /props", "POST /v1/chat/completions"]

    async def test_vllm_window_from_the_models_listing_and_a_missing_parser(self) -> None:
        server = Server(
            {
                ("GET", "/version"): (200, {"version": "0.10.1"}),
                ("POST", "/v1/chat/completions"): (200, answer("<tool_call>{}</tool_call>")),
            }
        )
        probe = await sp.probe_server(
            server.client(),
            base_url="http://h:8000/v1",
            api_key="k",
            flavour=sp.VLLM,
            model_ids=["Qwen/Qwen2.5-7B-Instruct"],
            models_payload=VLLM_MODELS,
        )
        found = probe.models["Qwen/Qwen2.5-7B-Instruct"]
        assert found.context_window == 32768
        assert found.tools is False
        assert (
            "--enable-auto-tool-choice --tool-call-parser <parser> (e.g. hermes"
            in found.warnings[0]
        )
        assert "docs for your model" in found.warnings[0]
        # The credential rides along, and only to the administrator's own server.
        assert {r.headers.get("authorization") for r in server.requests} == {"Bearer k"}

    async def test_sglang_tries_server_info_then_the_deprecated_path(self) -> None:
        server = Server(
            {
                ("GET", "/get_server_info"): (200, {"model_path": "x", "version": "0.5.3"}),
                ("POST", "/v1/chat/completions"): (200, TOOL_CALLS),
            }
        )
        probe = await sp.probe_server(
            server.client(),
            base_url="http://h:30000/v1",
            api_key=None,
            flavour=sp.SGLANG,
            model_ids=["m"],
        )
        assert probe.server == "SGLang 0.5.3"
        assert server.paths()[:2] == ["GET /server_info", "GET /get_server_info"]

    async def test_falls_back_to_the_models_listing_when_identity_is_silent(self) -> None:
        server = Server(
            {
                ("GET", "/v1/models"): (200, VLLM_MODELS),
                ("POST", "/v1/chat/completions"): (200, TOOL_CALLS),
            }
        )
        probe = await sp.probe_server(
            server.client(),
            base_url="http://h:8000/v1",
            api_key=None,
            flavour=sp.VLLM,
            model_ids=["Qwen/Qwen2.5-7B-Instruct"],
        )
        assert probe.models["Qwen/Qwen2.5-7B-Instruct"].context_window == 32768

    async def test_a_server_of_another_kind_is_flagged(self) -> None:
        server = Server(
            {
                ("GET", "/v1/models"): (200, LLAMACPP_MODELS),
                ("POST", "/v1/chat/completions"): (200, TOOL_CALLS),
            }
        )
        probe = await sp.probe_server(
            server.client(),
            base_url="http://h:8000/v1",
            api_key=None,
            flavour=sp.VLLM,
            model_ids=["m"],
        )
        assert "llama.cpp, not vLLM" in probe.warnings[0]

    async def test_a_timeout_is_a_warning_and_never_an_exception(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(404)

        probe = await sp.probe_server(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            base_url="http://h:8000/v1",
            api_key=None,
            flavour=sp.VLLM,
            model_ids=["m"],
        )
        assert probe.models["m"].tools is None
        assert "timed out" in probe.models["m"].warnings[0]

    async def test_at_most_a_handful_of_models_are_probed(self) -> None:
        server = Server({("POST", "/v1/chat/completions"): (200, TOOL_CALLS)})
        probe = await sp.probe_server(
            server.client(),
            base_url="http://h:8000/v1",
            api_key=None,
            flavour=sp.VLLM,
            model_ids=[f"m{i}" for i in range(20)],
        )
        assert len(probe.models) == sp.MAX_PROBED_MODELS
        posts = [r for r in server.requests if r.method == "POST"]
        assert len(posts) == sp.MAX_PROBED_MODELS
        assert json.loads(posts[0].content)["max_tokens"] <= 128

    async def test_ollama_probes_via_api_show_without_running_chat_completions(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path == "/api/version":
                return httpx.Response(200, json={"version": "0.6.5"})
            if request.url.path == "/api/show":
                model = json.loads(request.content)["model"]
                if model == "qwen3-vl:8b":
                    return httpx.Response(200, json=OLLAMA_SHOW_VISION_TOOLS)
                return httpx.Response(200, json=OLLAMA_SHOW_NUM_CTX)
            raise AssertionError(f"unexpected request {request.method} {request.url.path}")

        probe = await sp.probe_server(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            base_url="http://h:11434/v1",
            api_key=None,
            flavour=sp.OLLAMA,
            model_ids=["qwen3-vl:8b", "llama3.2:latest"],
        )
        assert probe.server == "Ollama 0.6.5"
        assert probe.warnings == ()
        qwen = probe.models["qwen3-vl:8b"]
        assert qwen.context_window == 40960
        assert qwen.tools is True
        assert qwen.reasoning is True
        assert qwen.input_modalities == ("text", "image")
        assert qwen.supported_features == ("tools", "reasoning")
        llama = probe.models["llama3.2:latest"]
        assert llama.context_window == 16384
        assert llama.tools is True
        assert llama.input_modalities == ("text",)
        # No chat completions ever sent: only version + /api/show.
        assert not any(r.url.path.endswith("/chat/completions") for r in seen)

    async def test_ollama_reuses_prefetched_show_without_extra_requests(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path == "/api/version":
                return httpx.Response(200, json={"version": "0.6.5"})
            raise AssertionError(f"unexpected request {request.method} {request.url.path}")

        probe = await sp.probe_server(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            base_url="http://h:11434/v1",
            api_key=None,
            flavour=sp.OLLAMA,
            model_ids=["qwen3-vl:8b"],
            models_payload={"_ollama_show": {"qwen3-vl:8b": OLLAMA_SHOW_VISION_TOOLS}},
        )
        assert probe.server == "Ollama 0.6.5"
        assert probe.models["qwen3-vl:8b"].input_modalities == ("text", "image")
        assert [r.url.path for r in seen] == ["/api/version"]

    async def test_ollama_older_server_without_capabilities_warns_without_inference(self) -> None:
        server = Server(
            {
                ("GET", "/api/version"): (200, {"version": "0.5.7"}),
                ("POST", "/api/show"): (200, OLLAMA_SHOW_LEGACY),
            }
        )
        probe = await sp.probe_server(
            server.client(),
            base_url="http://h:11434/v1",
            api_key=None,
            flavour=sp.OLLAMA,
            model_ids=["llama3.2:latest"],
        )
        assert probe.server == "Ollama 0.5.7"
        found = probe.models["llama3.2:latest"]
        assert found.context_window == 8192
        assert found.tools is None
        assert "0.6.4" in found.warnings[0]
        assert server.paths() == ["GET /api/version", "POST /api/show"]

    async def test_ollama_show_probes_all_models_beyond_generation_cap(self) -> None:
        server = Server(
            {
                ("GET", "/api/version"): (200, {"version": "0.6.5"}),
                ("POST", "/api/show"): (200, OLLAMA_SHOW_NUM_CTX),
            }
        )
        probe = await sp.probe_server(
            server.client(),
            base_url="http://h:11434/v1",
            api_key=None,
            flavour=sp.OLLAMA,
            model_ids=[f"m{i}" for i in range(12)],
        )
        assert len(probe.models) == 12
        assert not any(r.url.path.endswith("/chat/completions") for r in server.requests)

    async def test_ollama_show_timeout_is_a_warning(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/show":
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(200, json={"version": "0.6.5"})

        probe = await sp.probe_server(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            base_url="http://h:11434/v1",
            api_key=None,
            flavour=sp.OLLAMA,
            model_ids=["m"],
        )
        assert probe.models["m"].context_window is None
        assert "timed out" in probe.models["m"].warnings[0]

    async def test_ollama_before_thinking_capability_reports_it_as_unknown(self) -> None:
        server = Server(
            {
                ("GET", "/api/version"): (200, {"version": "0.8.0"}),
                ("POST", "/api/show"): (200, OLLAMA_SHOW_NUM_CTX),
            }
        )
        probe = await sp.probe_server(
            server.client(),
            base_url="http://h:11434/v1",
            api_key=None,
            flavour=sp.OLLAMA,
            model_ids=["llama3.2:latest"],
        )
        found = probe.models["llama3.2:latest"]
        assert found.reasoning is None
        assert any("0.9.0" in warning and "reasoning" in warning for warning in found.warnings)

    async def test_failed_prefetched_ollama_show_is_retried_and_stays_unknown(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path == "/api/version":
                return httpx.Response(200, json={"version": "0.9.0"})
            if request.url.path == "/api/show":
                return httpx.Response(500, json={"error": "unavailable"})
            raise AssertionError(f"unexpected request {request.method} {request.url.path}")

        probe = await sp.probe_server(
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            base_url="http://h:11434/v1",
            api_key=None,
            flavour=sp.OLLAMA,
            model_ids=["m"],
            models_payload={"_ollama_show": {"m": None}},
        )
        found = probe.models["m"]
        assert found.input_modalities == ()
        assert found.warnings
        assert [request.url.path for request in seen] == ["/api/version", "/api/show"]

    async def test_vllm_pointing_at_ollama_is_flagged_by_owned_by_library(self) -> None:
        server = Server(
            {
                ("GET", "/v1/models"): (200, OLLAMA_MODELS),
                ("POST", "/api/show"): (200, OLLAMA_SHOW_NUM_CTX),
            }
        )
        probe = await sp.probe_server(
            server.client(),
            base_url="http://h:11434/v1",
            api_key=None,
            flavour=sp.VLLM,
            model_ids=["llama3.2:latest"],
        )
        assert "Ollama, not vLLM" in probe.warnings[0]
        # Detected as Ollama, so it probed /api/show rather than /v1/chat/completions.
        assert not any(r.url.path.endswith("/chat/completions") for r in server.requests)


class TestSglangDeepseekV4:
    def shape(self, **payload: object) -> dict:
        body = {"model": "deepseek-ai/DeepSeek-V4-Flash", "messages": [], **payload}
        return SglangPlugin().prepare_payload(body, surface=ApiSurface.CHAT_COMPLETIONS)

    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
    def test_an_effort_turns_thinking_on_and_is_passed_through_unchanged(self, effort: str) -> None:
        out = self.shape(reasoning_effort=effort)
        assert out["chat_template_kwargs"] == {"thinking": True}
        assert out["reasoning_effort"] == effort

    def test_none_turns_thinking_off_and_sends_no_effort(self) -> None:
        out = self.shape(reasoning_effort="none")
        assert out["chat_template_kwargs"] == {"thinking": False}
        assert "reasoning_effort" not in out

    def test_the_clients_own_thinking_switch_is_kept(self) -> None:
        out = self.shape(reasoning_effort="high", chat_template_kwargs={"thinking": False})
        assert out["chat_template_kwargs"] == {"thinking": False}

    def test_no_effort_changes_nothing(self) -> None:
        assert "chat_template_kwargs" not in self.shape()

    def test_another_model_is_left_alone(self) -> None:
        out = SglangPlugin().prepare_payload(
            {"model": "Qwen/Qwen3-8B", "reasoning_effort": "low"},
            surface=ApiSurface.CHAT_COMPLETIONS,
        )
        assert out == {"model": "Qwen/Qwen3-8B", "reasoning_effort": "low"}

    def test_streams_still_ask_for_usage(self) -> None:
        out = self.shape(stream=True)
        assert out["stream_options"] == {"include_usage": True}
