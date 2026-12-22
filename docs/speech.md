# Speech

For developers, and for administrators who add speech models. Two routes turn speech into text: a file upload, and a live WebSocket.

**Redaction does not apply to audio.** The recording reaches the provider as it is; see [Audio is not screened](redaction.md#audio-is-not-screened).

## Speech to text: `/v1/audio/transcriptions`

`POST /v1/audio/transcriptions` serves models of kind **transcription**, with OpenAI's multipart form. `/v1/audio/translations` returns English text (no `language`).

| Field | Meaning |
|---|---|
| `file` | the audio, required |
| `model` | a transcription model you are granted |
| `language`, `prompt`, `temperature`, `timestamp_granularities[]` | forwarded |
| `response_format` | `json` (default), `text`, `verbose_json`, `srt`, `vtt`, returned as the provider answers |

Never streamed. A file over `GATEWAY_TRANSCRIPTION__MAX_UPLOAD_BYTES` (default 25 MB) is a 413. `GATEWAY_TRANSCRIPTION__TIMEOUT_SECONDS` (default 300) bounds the provider call. Only the OpenAI form fields are forwarded.

### Price of audio

Priced **per minute**, metered per second: `seconds / 60 × per_minute`. The seconds come from, in order:

1. the provider's reported duration (exact);
2. the file's header (checked against its size);
3. the file's size.

Only the first counts as exact usage. A model priced per token (`gpt-4o-transcribe`) is billed on tokens. A priced model with neither rate is a 400 `no_per_minute_price`, unless it is self-hosted and therefore free.

### Importing transcription models

Discovery recognises a model tagged `Transcription`, `STT`, `ASR` or `speech-to-text`, or one that takes only audio and returns text. A rate is read only when it names its unit; otherwise type a per-minute price. For Cortecs, choose the **Transcription** type in discovery.

### Cortecs limits

Checked against Cortecs, which you may meet elsewhere:

- `json`, `verbose_json` and `text` all return a JSON object; `verbose_json` has no segments.
- `srt` and `vtt` are refused with a 400; `/v1/audio/translations` answers 404.
- Reported seconds are the provider's and may differ from the file's length, and are what you are billed.

## Streaming transcription: `/v1/realtime`

`GET /v1/realtime?intent=transcription&model=<model>` is a WebSocket following OpenAI's Realtime transcription contract, so OpenAI's realtime libraries work.

### Which models

Only models with a native live mode; nothing is emulated. They carry `realtime_transcription` in `supported_features`:

- Mistral's realtime Voxtral models;
- models another Pystino lists as live;
- models on a **vLLM** or **OpenAI** provider that an administrator marks: add `realtime_transcription` under **Other features** on the model's page. OpenAI's protocol has not been run against OpenAI.

Other models are refused with 409 `realtime_transcription_unavailable`; use the file route. Your own provider models are not offered.

### Connect

Send `Authorization: Bearer <key or token>` on the upgrade (`api-key` also works). Browsers cannot set this header, so a web page must go through its own server. `intent=transcription` and `model` are required.

Refusals before the socket opens are ordinary HTTP errors: 401, 409, 400 (`unsupported_intent`, `model_required`, `no_per_minute_price`), 403 or 404 (access), 403 `transcription_not_allowed_under_redaction`, 429 `too_many_sessions` (three at once per user per worker) or `quota_exceeded`.

### Events

The server sends `session.created`. Send `session.update` before the first audio to set the format.

| You send | Meaning |
|---|---|
| `input_audio_buffer.append` `{audio}` | base64 PCM16, mono, 24 kHz (or 16 kHz, set in `session.update`) |
| `input_audio_buffer.commit` | end of a turn (there is no server voice detection) |
| `input_audio_buffer.clear` | drop the current turn |
| `pystino.session.end` | end now and get the cost before the close |

| You receive | Meaning |
|---|---|
| `input_audio_buffer.committed`, `.cleared` | acknowledgements |
| `…input_audio_transcription.delta` | text to append; never revised |
| `…input_audio_transcription.completed` | the turn's transcript and seconds |
| `…input_audio_transcription.failed` | that turn failed; the session goes on |
| `error` | `error.code` and `error.message` |
| `pystino.transcription.usage` | once, before the close: seconds, `cost`, `cost_currency` |

Options that cannot be honoured (`prompt`, `delay`, noise reduction, server turn detection, other sample rates, another model) produce an `error` and change nothing.

### Limits

Every limit sends an `error`, then closes.

| Limit | Code | Close |
|---|---|---|
| 30 minutes per session | `session_max_duration` | 1000 |
| 30 s without audio | `idle_timeout` | 1000 |
| audio faster than 2x real time (10 s burst) | `audio_rate_exceeded` | 1008 |
| message over 1 MB | `message_too_large` | 1009 |
| provider falls behind | `transcription_lagging` | 1013 |
| cost quota runs out | `quota_exceeded` | 1000 |
| provider fails | its code or `upstream_error` | 1011 |

On the first, second and sixth, buffered audio is still transcribed before the close.

### Cost

One usage record per session, billed on the **audio received**. The first 60 seconds are reserved against your quotas before the socket opens, then 60 more at a time. A refused top-up ends the session. A transcript is never logged.
