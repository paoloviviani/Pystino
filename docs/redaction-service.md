# Redaction service

Detection runs in a separate service (Presidio), so a heavy or crashing detector does not stall or take down the gateway. The gateway substitutes placeholders itself. This page is for operators; for what is hidden see [Redaction](redaction.md).

## Turn it on

In `deploy/.env`:

```bash
COMPOSE_PROFILES='authelia,redaction'     # add redaction to what you already have
GATEWAY_REDACTION__ENGINE='http'
REDACTION_PLACEHOLDER_KEY='…'             # openssl rand -hex 32; keep the value you already have
```

Then `docker compose up -d --wait`. The **Privacy: On / Off** switch on **Privacy → Pipelines** can turn screening off and on later without a restart; once it has been used, its choice wins over `GATEWAY_REDACTION__ENGINE`.

The published image finds **patterns only** (email, IBAN, cards, phone numbers and similar). Nothing is hidden yet: write a [policy](redaction.md) and a [pipeline](privacy-routing.md) next.

### Find names and places

Names, places and organisations need language models, which are not in a published image. From the repository root, build an image with the models you need:

```bash
docker build -t pystino-redaction:ner -f services/redaction/Dockerfile \
  --build-arg SPACY_MODELS="en_core_web_lg it_core_news_lg" .
```

Then set these in `deploy/.env` and run `docker compose up -d --wait`:

```bash
REDACTION_IMAGE='pystino-redaction:ner'
REDACTION_NLP_ENGINE='spacy'
REDACTION_LANGUAGE='en'                   # the language screened: one the image has a model for
```

The `it_*` models are licensed CC BY-NC-SA 3.0, for non-commercial use. Rebuild the image when you upgrade Pystino, and run `docker compose pull --ignore-pull-failures` then, because a locally built image cannot be pulled.

## Detectors

**Privacy → Detectors** switches patterns, spaCy and GLiNER on or off. A detector that an active policy uses cannot be switched off (409). The console cannot enable a detector the image was not built with. Switching a family off keeps the rules and warns that their types would reach providers unprotected. The starting position can be set with `GATEWAY_REDACTION__PRESIDIO_PATTERN_MATCHING` and `GATEWAY_REDACTION__PRESIDIO_NER` in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list); a console choice wins.

Changes are audited and reach every worker within ten seconds. Switching to something that redacts less asks for an optional reason.

The tab also sets which entity types users may name in their own policies.

## NER engines: spaCy and GLiNER

Pattern formats run whatever the engine. A policy picks an engine; one not in the image, or unreachable, means the request is **refused** (503), never screened by another.

| | spaCy | GLiNER |
|---|---|---|
| Model | `en_core_web_*`, `it_core_news_*` | `urchade/gliner_multi_pii-v1` (Apache-2.0, multilingual) |
| Types | person, location, organisation, NRP | also date, health insurance id, medical condition, medication, and custom ones |
| Speed, memory | about 0.2 ms a token, 0.7 GB | 5 to 10 ms a token on CPU, 2.5 GB |
| In every image | yes | only if built in |

Two variables of the `redaction` container, set in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list): `REDACTION_NER_DEFAULT` (`spacy`) picks the engine for policies that name none, and `REDACTION_GLINER_LABELS` changes the map from GLiNER labels to entity types. Build GLiNER in, then name the image as [above](#find-names-and-places):

```bash
docker build -t pystino-redaction:gliner -f services/redaction/Dockerfile \
  --build-arg GLINER_MODEL=urchade/gliner_multi_pii-v1 \
  --build-arg GLINER_REVISION=1fcf13e85f4eef5394e1fcd406cf2ca9ea82351d \
  --build-arg GLINER_TOKENIZER_REVISION=a0484667b22365f84929a935b5e50a51f71f159d .
```

That image is about 4.8 GB (1.3 GB without). GLiNER loads at start (about 20 s) and handles one request at a time.

**Custom types** (GLiNER only): an `UPPER_SNAKE` name and a phrase such as "project code name", at most 30 per request, 64 and 80 characters.

## Phone numbers and countries

The service takes a number for a phone number when it is valid, with that country's prefixes and lengths, in any of the countries it checks: Italy, US, UK, Germany, France, Spain, Switzerland and Austria. Nothing in the digits tells a mobile number from a file size: `37957422886` fits an Italian mobile prefix. Measured on 3,000 random numbers of each length, taken for a phone number:

| Digits | All eight countries | Italy alone |
|---|---|---|
| 9 | 48% | 11% |
| 10 | 46% | 12% |
| 11 | 13% | 8% |

`REDACTION_PHONE_REGIONS`, a variable of the `redaction` container set in [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list), narrows the countries, for example to `IT`:

```yaml
services:
  redaction:
    environment:
      REDACTION_PHONE_REGIONS: IT
```

Numbers written with `+` and a country code are still found for every country. Foreign numbers written without it, such as `212-555-0123`, no longer are.

**With spaCy, most phone numbers are not hidden at the default threshold of 0.5.** They score 0.4, and 0.75 only near one of the English words "phone", "number", "telephone", "cell", "cellphone", "mobile" or "call"; "telefono" does not count. To hide them, set the threshold of `PHONE_NUMBER` in the policy to 0.4 or lower. Without a language model, and with GLiNER, they always score 0.75.

## Screening time limit

`GATEWAY_REDACTION__TIMEOUT_SECONDS` (default 30). Screening large tool results can take seconds. On timeout the request is **refused** (`redaction_timeout`; `redaction_unreachable` if the service is down); the log names the size and engine, never the text. `GATEWAY_REDACTION__FAIL_OPEN=true` forwards the text **unredacted** instead and logs it loudly. `deploy/compose.yaml` fixes it at `false`; changing it takes [a `compose.override.yaml`](deployment.md#settings-that-envexample-does-not-list).

## Capacity

Detection results are cached per gateway process, so more workers lower the hit rate. Not running a policy where none is needed is the largest saving.
