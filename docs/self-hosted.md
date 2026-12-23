# Self-hosted servers

For administrators who serve models on their own hardware with vLLM, SGLang or llama.cpp.

1. On **Providers**, choose **Add provider** and pick the server under **Provider**.
2. Type its address, ending in `/v1`, for example `http://gpu-server.example.org:8000/v1`. The gateway runs in a container, so `localhost` there is the container itself, not your host: use a name or address the container can reach. Make the server listen on that address, not only on `127.0.0.1`.
3. Add a key only if the server was started with one.
4. On **Models**, choose **Discover from providers**, import the models, and grant them to [groups](groups.md).

If your [privacy pipelines](privacy-routing.md#scope) guard remote providers, leave this one out of their target: text sent to it stays on your network.

## Self-hosted servers: vLLM, SGLang, llama.cpp

- **Free.** Every model imports with a price of 0 (*free (self-hosted)*). Tokens are still counted, so quotas and reports work. A price you add with a blank unit stores 0 for it. Paid providers cannot import unpriced models.
- **Kinds.** Where the server lists a model's `task`, discovery uses it (speech recognition is transcription, text to speech is speech, feature extraction embedding, text generation chat, text-to-image image). Other tasks are not offered.

### Flags each server needs

| Server | Tools | Reasoning | Other |
|---|---|---|---|
| vLLM | `--enable-auto-tool-choice --tool-call-parser <parser>` | `--reasoning-parser <parser>` | |
| SGLang | `--tool-call-parser <parser>` (DeepSeek V4: `deepseekv4`) | `--reasoning-parser <parser>` (`deepseek-v4`) | `--enable-cache-report` |
| llama.cpp | `--jinja` | `--reasoning-format deepseek` | |

Without the tools flag, a model answers a tool request with raw markup as text, and agents and the chat's tools fail.

### The server probe

On discovery, import and **Check the server** the gateway asks the server what it is and sends one small chat request per model (at most 8). It finds the server kind, context window (llama.cpp reports one slot's window), whether tool calls work (and warns which flag is missing) and whether reasoning is separated. It **only proposes**: you confirm, and a value you set is never overwritten. These requests are not billed.

## Reasoning effort

- A model can have a **default effort** (`none` to `max`), applied to chat requests that name none. For SGLang with a DeepSeek V4 model (name containing `deepseek-v4`), any effort but `none` also switches thinking on.
- You can **declare** which efforts a model accepts (`off`, `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`); `/v1/models` shows them as `reasoning_efforts` so clients offer only those. The gateway does not reject others, and the default must be one of them.

llama.cpp's reused prompt tokens are recorded as cached. vLLM's per-chunk usage is counted once.
