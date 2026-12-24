# Speech

For developers, and for administrators who add speech models. Two routes turn speech into text: a file upload, and a live WebSocket. One turns [text into speech](#text-to-speech-v1audiospeech).

**Redaction does not apply to recorded audio.** The recording reaches the provider as it is; see [Audio is not screened](redaction.md#audio-is-not-screened). The text sent for speech synthesis is screened.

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

## Text to speech: `/v1/audio/speech`

`POST /v1/audio/speech` serves models of kind **speech**, with OpenAI's JSON body, and answers one audio file.

| Field | Meaning |
|---|---|
| `model` | a speech model you are granted, required |
| `input` | the text to speak, required |
| `instructions` | style directions in words, optional |
| `voice` | a voice id of at most 200 characters, optional. Without it, none is sent and the provider's default applies; a provider that requires a voice refuses the request |
| `speed` | 0.25 to 4, default 1 |
| `response_format` | `mp3` (default), `wav`, `opus`, `flac`, `aac`, `pcm` |

**Any other field is ignored, not forwarded**, because it may carry text that nothing screened. Provider extensions such as voice mixing options therefore do not work, apart from what fits in `voice`.

Administrators can try a speech model on the console's [**Speech** screen](console.md#administration).

The reply's file name takes the extension of the format that came back. A reply that says it is WAV but has no WAV header is a 502, since no player can open it. A WAV whose header holds placeholder lengths, as Kokoro sends, gets the real ones.

Streaming is refused (`stream: true` is a 400 `stream_unsupported`). `input` and `instructions` together may hold at most `GATEWAY_SPEECH__MAX_INPUT_CHARACTERS` (default 10000) characters; longer is a 400 `input_too_long`. `GATEWAY_SPEECH__TIMEOUT_SECONDS` (default 300) bounds the provider call. Set either in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list). A reply that is empty or not audio is a 502.

### Voices

`GET /v1/audio/voices?model=<model>` lists a speech model's voices and writes no usage record. The gateway asks the provider for that model's voices, adds up to three languages to a voice's name where the provider gives them (`Amy (en-GB)`), and takes the default from the provider's `default_voice` or the voice it marks as default:

```json
{"voices": [{"id": "af_heart", "name": null}], "default_voice": null}
```

The voice list of an alias comes from its first target, so leave the voice empty on an alias that mixes providers.

`name` and `default_voice` are `null` when the provider gives none. A provider with no voice list (it answers 404 or 405, as OpenAI does) gives an empty list; type a voice id it documents.

### Redaction

`input` and `instructions` are screened by your [privacy rules](privacy.md) like any other text, and the provider receives the redacted form. The audio is made from that form, so **a hidden name is spoken as its placeholder**; nothing restores it in the audio. A rule that blocks refuses the request.

### Price of speech

Give a speech model one of two rates. It counts as priced with either. On a provider that is not a server you run, a model whose price has neither is refused (400 `no_speech_price`), unless the provider is billed as **provider reported** and states what speech cost (Eden AI). With no price at all, it depends on the provider's billing. With your own prices, the model is served and recorded at no cost, so type a price before you grant it. With **provider reported**, it is charged what the provider states, and refused if the provider states nothing for speech.

A speech model served through **another Pystino** needs a price typed here: the audio reply carries no charge, so there is nothing to bill from. Without one it shows as needing a price, and with **provider reported** billing (the default for this type) it is refused.

A provider that bills audio output (a catalogue price with an output token rate and none per character) is imported without a price; type one.

| Rate | Billed on |
|---|---|
| **per million characters** (`per_mchar`) | the characters of `input` and `instructions` as sent to the provider (after redaction), **spaces included** |
| **input per million tokens** | the gateway's own estimate of those tokens: the provider returns audio and no counts |

With both set, both are charged; set the input rate to 0 when you price by the character.

A provider set to pass-through can still charge for a reply that the gateway refuses as unusable.

OpenAI and ElevenLabs count spaces. **Eden AI does not**, so the computed figure can be a little above its bill; a provider set to **provider reported** billing is charged the exact amount Eden AI states ([Eden AI](#eden-ai)). Audio output is not priced: for a provider that charges for it, use pass-through billing, or set a rate that approximates the charge.

### Set it up

With [Kokoro-FastAPI](https://github.com/remsky/Kokoro-FastAPI), add a [provider](providers.md) of type **Kokoro** with the service's `/v1` address (for example `http://kokoro:8880/v1`); a key is optional. Then import `kokoro` with *Discover from providers* on **Models** and grant it. It is imported at a price of zero; set a rate on the model afterwards if you want to charge for it. On a processor without a graphics card, 10,000 characters can take a few minutes; `GATEWAY_SPEECH__TIMEOUT_SECONDS` is the limit. The gateway loads no Kokoro runtime itself, and asks Kokoro for the whole file rather than a stream.

With another provider that has OpenAI's `/audio/speech` route, add it under its usual type, then a model of kind **Speech** with the provider's model name.

### Eden AI

1. Add a [provider](providers.md) of type **Eden AI** with your key.
2. On **Models**, *Discover from providers*, import its speech models (`provider/model`, for example `openai/tts-1`). Each comes with Eden's price per million characters.
3. Grant them.

- **Voices** are listed for the model you choose, with their languages.
- **Cost.** Eden states the exact charge of each request. It is recorded as `upstream_cost`, and billed as it is when the provider's billing mode is **provider reported**. Eden does not count spaces; the gateway's own figure does, so it can be a little higher.
- **Formats.** Choose the format the model supports. A reply is named after the format that came back (Gemini answers WAV to an `mp3` request), and a WAV with no header (`amazon/neural` with `wav` sends bare audio) is refused with a 502.
- **Models priced on audio tokens** (the Gemini ones) are not offered by discovery: the gateway cannot count them. To use one, add it by hand on a provider with **provider reported** billing and a fallback rate.

Discovery recognises a model tagged `TTS` or `text-to-speech` (a bare `speech` tag only when the model returns no text and takes no audio), one with the `text-to-speech` task, or one that takes only text and returns only audio. A transcription tag wins over a speech tag. Otherwise choose **Speech** when you import.
