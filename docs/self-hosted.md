# Self-hosted servers

For administrators who serve models on their own hardware with vLLM, SGLang, llama.cpp or Ollama.

1. On **Providers**, choose **Add provider** and pick the server under **Provider**.
2. Type its address, ending in `/v1`, for example `http://gpu-server.example.org:8000/v1` (or `http://gpu-server.example.org:11434/v1` for Ollama). The gateway runs in a container, so `localhost` there is the container itself, not your host: use a name or address the container can reach. Make the server listen on that address, not only on `127.0.0.1` (for Ollama, set `OLLAMA_HOST=0.0.0.0`).
3. Add a key only if the server was started with one.
4. On **Models**, choose **Discover from providers**, import the models, and grant them to [groups](groups.md).

If your [privacy pipelines](privacy-routing.md#scope) guard remote providers, leave this one out of their target: text sent to it stays on your network.

## Self-hosted servers: vLLM, SGLang, llama.cpp, Ollama

- **Free.** Every supported model imports with a price of 0 (*free (self-hosted)*); models with unsupported capabilities are blocked as described below. Tokens are still counted, so quotas and reports work. A price you add with a blank unit stores 0 for it. Paid providers cannot import unpriced models.
- **Kinds.** Where the server lists a model's `task`, discovery uses it (speech recognition is transcription, text to speech is speech, feature extraction embedding, text generation chat, text-to-image image). Other tasks are not offered. For Ollama, discovery reads each model's capabilities from `/api/show`, so embedding models (such as `bge-m3` or `all-minilm`) are classified as embedding even without `embed` in the name. Capabilities other than completion/embedding tasks and the vision, tools and thinking modifiers are blocked with a reason rather than imported as chat; this includes Ollama's native `decision`, `speech`, `audio` and `image` capabilities. The native `/v1/systemone` decision API is not implemented by this integration.

### Flags each server needs

| Server | Tools | Reasoning | Other |
|---|---|---|---|
| vLLM | `--enable-auto-tool-choice --tool-call-parser <parser>` | `--reasoning-parser <parser>` | |
| SGLang | `--tool-call-parser <parser>` (DeepSeek V4: `deepseekv4`) | `--reasoning-parser <parser>` (`deepseek-v4`) | `--enable-cache-report` |
| llama.cpp | `--jinja` | `--reasoning-format deepseek` | |
| Ollama | none (per-model template) | none (per-model template) | `OLLAMA_HOST=0.0.0.0` for container access |

Without the tools flag on vLLM, SGLang or llama.cpp, a model answers a tool request with raw markup as text, and agents and the chat's tools fail.

### The server probe

On discovery, import and **Check the server** the gateway asks the server what it is and checks its models:

- **vLLM, SGLang, llama.cpp:** sends one small chat request per model (at most 8). It finds the server kind, context window (llama.cpp reports one slot's window), whether tool calls work (and warns which flag is missing) and whether reasoning is separated.
- **Ollama:** reads `/api/version` and `POST /api/show` for each model without loading it into memory or running inference. It finds the context window (`num_ctx` from the Modelfile if set, otherwise `<arch>.context_length`), task (chat vs embedding), vision (`input_modalities`), tools and thinking (`reasoning`). Capability reporting requires Ollama 0.6.4 or newer; older versions still report context length. The `thinking` capability was added in 0.9.0, so earlier versions leave reasoning unknown rather than claiming it is unsupported.

The probe **only proposes**: you confirm, and a value you set is never overwritten. These requests are not billed.

## Reasoning effort

- A model can have a **default effort** (`none` to `max`), applied to chat requests that name none. For SGLang with a DeepSeek V4 model (name containing `deepseek-v4`), any effort but `none` also switches thinking on.
- You can **declare** which efforts a model accepts (`off`, `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`); `/v1/models` shows them as `reasoning_efforts` so clients offer only those. The gateway does not reject others, and the default must be one of them.

llama.cpp's reused prompt tokens are recorded as cached. vLLM's per-chunk usage is counted once.
