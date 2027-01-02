# Changelog

Notable changes to Pystino for operators of the gateway, newest first. Each release is a git tag `vX.Y.Z`; "Paired with Cerea" names the Cerea release it was tested with. Versions before 0.24.0 were reconstructed from the project history.

## Unreleased

## v0.54.0 — 2027-01-02

Paired with Cerea 0.109.0.

- **Going back to 0.53.0** needs no database step. First look at your files in `providers.d`: 0.53.0 does not start if one of them uses a field that is new in this version (`model_list`, `models`, `price_file_tag`, `models_dev_tag`, `thinking_field`). Remove those fields, or move the files out of the folder. The same goes for a file that uses `plugin: ollama_cloud` or changes the built-in `ollama-cloud` entry: move it out of the folder. Then put the 0.53.0 files back and run `docker compose up -d --wait`. An **Ollama Cloud** provider can stay, but 0.53.0 does not check its key.
- **Missing prices can come from two public lists (gateway, console).** **Fill missing prices from LiteLLM** is now **Fill missing prices from public sources**, with a choice: **Both, the higher price** (default), **LiteLLM** or **models.dev**. Both lists are kept by volunteers. A list that cannot be read fills nothing, also under **Both**, so a price is never lower than the one previewed. With **Both** or **models.dev** the gateway downloads `https://models.dev/api.json`; allow that address if outgoing traffic is filtered. If you call the API, `fill_missing_prices=true` now reads both lists unless you pass `public_source`. [Where a price comes from](https://paoloviviani.github.io/Pystino/prices/#where-a-price-comes-from) has the details.
- **A public list's 0 is no longer taken as free (gateway).** A model for which a list states 0 for both input and output now stays unpriced; type 0 if it is free. Before, LiteLLM's such rows imported as free.
- **Ollama Cloud is a built-in provider (gateway).** **Add provider** lists **Ollama Cloud (OpenAI-compatible)**. Discovery reads context windows, tools, reasoning levels and the Clef decision models from Ollama's lists. Ollama reports no cost, so the recorded cost is an estimate from token counts and static token prices, filled from the public lists. **Test** checks the key. [Providers](https://paoloviviani.github.io/Pystino/providers/#ollama-cloud) says what is not supported. First contributed by Marco Edoardo Santimaria.
- **A picture inside a decision request is no longer dropped (gateway).** On a provider that speaks only System One (Melious, Eden AI), a picture in a message under `input` was left out and the question answered without it. Such a request is now refused; send pictures in `images`.
- **A provider file can say how to read the provider's model list, and state model facts, a price-file name and the field for earlier thinking (gateway).** Five new fields in `providers.d`: `model_list` (where prices, limits and features are in the list, with the currency and whether prices are per token or per million), `models` (facts per model, written by hand), `price_file_tag` (the provider's name in LiteLLM's price file), `models_dev_tag` (its id on models.dev) and `thinking_field` (the message field in which the provider reads a model's earlier thinking; Chat Completions requests are adjusted to it). [Add a provider with a file](https://paoloviviani.github.io/Pystino/add-provider-file/) has the steps and examples.
- **Your own entries are grouped in Add provider (console).** Entries that come only from your files are under **From your files**, and the two generic types link to the how-to page.
- **Test says when the key was not checked (gateway).** If a provider gives its model list without a key too, **Test** still passes and says that the key was not checked.
- **`GATEWAY_SHOW_API_KEYS` can be set in `.env` with Pystino alone.** This repository's `deploy/` now passes it to the gateway, so it no longer needs `compose.override.yaml`.

## v0.53.0 — 2026-12-31

Paired with Cerea 0.107.0.

- **Users can be shown an API key again, if you turn it on (gateway, console).** With `GATEWAY_SHOW_API_KEYS=true` (off by default; needs `GATEWAY_SECRET_KEY`), a new key is also stored encrypted, and its owner can see it on **API keys** after signing in again. Whoever has both the database and the encryption key can then read those keys. It needs an identity provider that sends `auth_time`. Read [Showing API keys again](https://paoloviviani.github.io/Pystino/deployment/#showing-api-keys-again) first. In this release's own `deploy/` (Pystino alone), `.env` does not pass `GATEWAY_SHOW_API_KEYS` through to the gateway: set it in `compose.override.yaml`.
- **Web search has one table, *Who searches with what* (gateway, console).** It replaces *Who may search* and *Which backend each group searches through*. Each group has one choice, **Searches with** (a backend, or **Off**), and **Also allowed** for programs that ask for another backend by name. Choosing a backend grants it to the group and removes the grant of the one it replaces; **Off** removes that grant too. [Web search](https://paoloviviani.github.io/Pystino/search/#who-searches-with-what) has the details.
- **Check the table on Web search after the update.** A group granted exactly one usable search backend and with none chosen now searches with it, so its chats and requests can search. A group granted several stays **Off**, with its grants under **Also allowed**, until an administrator chooses. New migration `0102` (data only).
- **Going back to 0.52.0 takes a step first.** Migrations `0102` and `0103` (one new column, `api_keys.secret_encrypted`) are new, and 0.52.0 does not start on the new database. Run this before you change the version. It undoes both: the choices `0102` made stay, the stored copies of API keys are lost, and the keys keep working.

  ```bash
  docker compose stop gateway
  docker compose run --rm migrate alembic -c apps/gateway/alembic.ini downgrade 0101
  ```

  Then put the 0.52.0 files back and run `docker compose up -d --wait`. If a user was shown a key again, their **Activity** on **Users** does not load on 0.52.0 until you update again: that version cannot read the `api_key.show` audit entry. The same goes for `GET /api/admin/identity-events` when its results include one.
- **For API clients (gateway).** A search backend's model card has a new field, `search.default`. `PUT /api/admin/groups/{id}/search-backend` now grants the backend itself (no more 409 for one not granted), replaces the previous grant, and accepts an alias of a search backend. Deleting an alias a group searches with is refused (409), as deleting such a model already was. The change of a group's backend is now in the audit log (`group.update`), which can be filtered to groups.
- **Readability pass on the console.** Cards, summary lines, tables, choices and folded sections look the same everywhere, texts are shorter, colour marks only what needs attention, and most tables stack on a phone. On a model's page the price history spans the page, above the forms, and **Append price** is now **Add price**. On Groups, "Administrators always have the console." is said once, under the table. On Users the identity provider's address shows once users come from more than one. In **Routing**, public aliases read "Public" under Access, and each failover mode is explained when selected. The same pass covers Privacy and the user's pages: a detector is a card with a switch, a stored pattern's placeholder sits in its row, a policy's edit dialog names it, and API keys, the request log and a pipeline's rules fit a phone. A quota counted in requests or tokens no longer shows its window twice, counts read "1 request" rather than "1 requests", and the text on your own providers no longer says their usage is shown to you only: administrators see its totals. In the pipeline editor, moving between kinds or between who and where choices keeps what each held, and only the selected one is saved. Delete and Revoke buttons are red, and on a phone a stacked row shows each label beside its value.
- **Public is set in the Access section (console).** On a model's page it replaces the **Make public** button. In an alias's dialog it is saved as soon as it is ticked, like the grants, and **Save alias** no longer changes it. **Session stickiness** is always shown.
- **The search box on Models lines up with the filters beside it (console).** The number of matches moved under the row.
- **The price form shows only the rates the model is billed by (console).** It showed every rate for every kind. An OCR model asks for a rate per page only, a rerank model for an input rate (and any other token rate its current price charges), a search model for a rate per search. A transcription or image model billed per token has those rates under **Priced by token instead**. The price history shows the columns of the model's kind, plus any that an older price used. **Refresh prices** no longer shows "0 / page" for a self-hosted model priced by token.
- **An image model imported with a typed token price needs both rates (gateway).** An input rate alone was accepted, and the pictures' output tokens were then recorded at zero cost. Give input and output per million tokens, or a rate per image, as on the model's page. Models already imported this way keep their price: add a new one on the model's page.
- **A search model's price can be added with a rate per search alone (gateway).** `POST /api/admin/models/{id}/prices` asked for token rates on it. Searches through `/v1/search` are still billed at the backend's price on **Web search**, not at this rate.
- **Quotas, API keys and User profile replace Overview (console).** The console opens on **Quotas**. **API keys** has the keys and the coding-agent setup. **User profile** has your default billing group, your password (with an external sign-in provider, it says that the password is changed there) and your groups; the account menu links to it and no longer has those two entries. The count of groups is gone.
- **One Privacy page for users (console).** **Redactions** and **Privacy pipelines** are now one **Privacy** page with the tabs **Pipelines**, **Policies**, **Test** and **Redactions report**; `/console/redactions` redirects there and keeps its query. The form for your own policy was redone: known types of data come from a searchable list, also when any type is allowed, and an incomplete entry cannot be saved. Wording on the privacy screens no longer says a policy decides how something is hidden; the pipeline's rule does. All tab bars look the same.
- **"Date or time" can be saved in a user's policy with the NER engines off (gateway).** A type found by a pattern as well as by a model was offered to users and then refused.
- **Back to Cerea (console).** When Pystino is installed with Cerea, the console's top bar has a link back to the chat, for users and administrators, on computers and phones. It uses the address the deploy kit already sets (`GATEWAY_CHAT__URL`); without one there is no link.
- **A price can be added with only the rates the model's kind is billed by (gateway, console).** The price form on a model's page, and `POST /api/…/models/{id}/prices`, asked for input and output token rates on every model. A transcription model now needs only its rate per minute (or both token rates), an OCR model its rate per page, an embedding or rerank model only the input rate, and image and speech models their own unit; the unused token rates are stored as zero. Chat and decision models still need both. An OCR price without a rate per page is now refused, since OCR is billed per page only (except on a self-hosted server). The page's price summary shows the rates the model is billed by.
- **Changing a model's kind at import no longer keeps a price that cannot bill it (gateway, console).** A provider's token price stayed on a row changed to Transcription or OCR: the row's price was kept and its requests were recorded at zero cost when the provider's reply has no token count. Such a row now asks for the new kind's rate. Models already imported this way are listed as "Needs a price" on **Models**: add a price per minute (per page for OCR) on the model's page. The exception is a transcription model that is really billed per token (`gpt-4o-transcribe`), whose token price keeps working. Usage already recorded keeps its cost.

## v0.52.0 — 2026-12-29

Paired with Cerea 0.106.0.

- **Going back to 0.51.2** needs no database step: put its files back and run `docker compose up -d --wait`.
- **Users can change their own password (gateway, console).** With the bundled Authelia, the account menu has **Change password…**, which asks for the current password and needs no mail server. An option also signs the user out everywhere else. After 5 wrong attempts in 15 minutes, further ones are refused. [Bundled accounts](https://paoloviviani.github.io/Pystino/bundled-accounts/#changing-your-own-password) has the details.
- **A user who was signed out has to type the password again (gateway).** With the bundled Authelia, a console session ended by disabling the user could come back without a password, once the user was enabled again, while Authelia still remembered the browser.
- **Users can set quotas on their own (BYOK) providers and models (gateway, console).** With the `byok` capability, **Add a quota** on **Overview** also lists the user's own providers, marked "(yours)", and accepts their models as `my/<name>`. Such a quota counts only requests to that provider or model. Administrators' quotas, and users' quotas that name no provider or model of their own, still never count or refuse own-key requests. A provider or model with a quota on it is deleted after the quota. Merging or deleting a user removes their quotas on their own providers. No migration and no new setting.
- **Cost quotas count the amount charged, at once (gateway).** For a provider billed at its reported cost (`provider_reported`), a cost quota counted the model's catalogue price, or nothing without one, until the counters were next recomputed from the records. It could therefore let requests through after the limit. It now counts the amount charged. On such providers a cost quota may be reached sooner than before.
- **The cost a provider reports is charged in any currency (gateway).** For a provider billed at its reported cost (`provider_reported`), the reported cost was ignored, and the model's own price charged, when both were in a foreign currency. It is now converted at the day's rate and charged. **Recorded costs change for new requests** on such providers, up or down; records already written stay as they are. The report by model shows the charge as well, instead of the model's own price, unless that price is in a third currency.
- **The administrators' page of users' own providers names the right currency (gateway).** Costs in the billing currency were labelled with the currency of the model's price.
- **OpenRouter requests are recorded and charged (gateway).** OpenRouter's cost was stored with the unit "credits", which PostgreSQL refused together with the rest of the row, in either billing mode: the request was closed about an hour later as abandoned, with a cost estimated from the prompt alone. A credit is a US dollar, so the cost is now recorded in USD, and charged at the day's rate when the provider is billed at its reported cost. Real spending on OpenRouter shows in reports and cost quotas from this version on; earlier requests keep their estimate.

## v0.51.2 — 2026-12-28

Paired with Cerea 0.103.0.

- **Going back to 0.51.1** needs no database step: put its files back and run `docker compose up -d --wait`.
- **The console shows the addresses for other coding agents (console).** Overview, and the dialog that shows a new API key, now give the base URL for OpenAI-compatible agents (Cline, Continue, Aider) with a copy button, and say how to set up Claude Code. [Coding agents](https://paoloviviani.github.io/Pystino/coding-agents/#other-coding-agents-cline-continue-cursor-claude-code) has the details.

## v0.51.1 — 2026-12-27

Paired with Cerea 0.102.0.

- **Going back to 0.51.0** needs no database step: put its files back and run `docker compose up -d --wait`.
- **Two users created right after one another can both sign in (gateway).** With the bundled Authelia, a user created, or a password reset, within half a second of another change was not taken over by Authelia until something else changed or it was restarted. If a user cannot sign in for this reason, run `docker compose restart authelia` once after the update.
- **The login name of a deleted user can be used again (gateway).** With the bundled Authelia, creating a user under it was refused as already existing. This includes users deleted before the update.
- **Check for logins left behind (bundled Authelia).** Before 0.51.1, deleting a user who had never signed in left their login in Authelia, and the login still works. The update does not remove logins left earlier. After updating, list the logins and their emails, from the folder of your compose file:

  ```sh
  docker compose exec -T gateway python -c "from pathlib import Path; from gateway.directory.authelia_users import UsersFile; [print(u.username, u.email) for u in UsersFile(Path('/authelia/users_database.yml')).users()]"
  ```

  Compare them with the users in the console, where a user created there shows `sign-in:` and the login. Remove a login only if you know that its user was deleted: the first administrator, and a login you added to the file by hand, are not in the console until they sign in. To remove one, put it in place of `NAME`:

  ```sh
  docker compose exec -T gateway python -c "from pathlib import Path; from gateway.directory.authelia_users import UsersFile; UsersFile(Path('/authelia/users_database.yml')).delete('NAME')"
  ```

  A deleted user who has signed in again is in the console as a new user: delete them there.

- **An image model can be priced per image alone (console).** On the model page, "New price" also asked for input and output token rates; they can now stay empty when a rate per image or per size is given.
- **A free image model is no longer flagged "Needs a price" (gateway, console).** A rate of 0 per image counts as a price. Discovery stores one for a model the provider gives away, such as Cortecs' Stable Diffusion XL.
- On a phone, the model page no longer runs off the right edge of the screen when the model has a price history.

## v0.51.0 — 2026-12-27

Paired with Cerea 0.101.0.

- **Going back to 0.50.0** needs no database step: put its files back and run `docker compose up -d --wait`. Redaction then reads fewer parts of a request again, and a Claude conversation with thinking that is open at that moment can be refused as described below: start a new one.
- **Numbers in tool-call arguments are screened too (redaction).** A hidden number reaches the provider as its placeholder, and where the tool takes a number it comes back to the tool as a number. A long number, such as an id of 9 to 11 digits or an epoch time, can be taken for a phone number, as in text; see [which countries count](https://paoloviviani.github.io/Pystino/redaction-service/#phone-numbers-and-countries). No new setting.
- A keepalive in the middle of a placeholder no longer leaves it unrestored in a streamed reply or tool call.
- **Streamed tool calls of Mistral models arrive whole when redaction restores a value (gateway).** Mistral 5 Nano can send the end of a call in two pieces at once. When a rule had hidden a value in the request and restored it in the reply, the first piece and the text held back with it were lost on streamed chat completions, and the tool got broken JSON. This was also in 0.50.0.
- **A decision model on an OpenAI-compatible provider must answer with one word (gateway).** Its answer now counts only when it is yes or no and nothing else; otherwise there is no verdict, and Cerea's reviewer asks the user. Granite Guardian works as before. A model that thinks first, or adds an explanation, cannot be a decision model: if you registered one, replace it. Run the console's test of your decision models after the update.
- **Redaction reads more kinds of conversation item (gateway).** On chat completions, Responses and Messages, it screens the text of custom, MCP and built-in tool calls, of tool results (on Messages, not the results of tools the provider runs itself), documents, search results and citations, a chat `prediction` and the variables of a Responses `prompt`; in the inputs of server and MCP tools on Messages, only values hidden elsewhere in the request are replaced; a file name keeps a common extension; a custom tool's input gets the real values back like other tool arguments. See docs/redaction.md for what is screened and its limits. A Claude conversation with thinking that is open during the update, and whose earlier messages (tool calls, documents, search results) hold a value that is now hidden, can be refused with "bound to a different conversation": start a new conversation. The variables of a Responses `prompt` now count in the gateway's own estimate of input tokens (input limit, quota reservation, and the bill when the provider reports no usage). No new setting.
- **Rules that block, and the conditions of privacy pipelines, act on these parts too.** A conversation that passed before can be refused after the update when an earlier tool call or document holds something a rule blocks.
- **Mistral's reasoning models work with coding agents (gateway).** On chat completions to a Mistral (direct) provider, a conversation that sent earlier reasoning back failed with HTTP 422 from the second step, in any coding agent (opencode, Mistral Vibe). The gateway now sends that reasoning in the form Mistral accepts, and gives clients Mistral's own reasoning as `reasoning_content`. It also sends the output limit as `max_tokens`: Mistral does not list the newer `max_completion_tokens`, which opencode uses. No new setting.
- **Discovery reads what Mistral says about its models (gateway).** On a provider of type Mistral, each model comes with its kind (chat, embedding, OCR, transcription, speech), context window, image and audio input, tools and reasoning, and with its reasoning efforts where Mistral publishes them (Mistral 5 Nano and Flash, Large 4, Medium 3.5, Small 4, GLM 5.3, 5.3 Flash and 5.4, DeepSeek V4.1 Flash). Prices come from Mistral's price page as read on 2026-12-26 (USD, 1.1 times per token on the EU and US endpoints), without a tick, for the models it prices and gives an API name; check them against your invoice, and type them again when Mistral changes them. Medium 3.5 and Voxtral Small are listed without a price. Moderation and classification models are no longer offered. Models already imported do not change. No new setting.
- **"Fill missing prices" finds Mistral and Nebius prices (gateway).** The community file writes their models as `mistral/<model>` and `nebius/<model>`, so none ever matched. On any provider, a filled price now keeps what the provider's own list says about the model, and token prices are no longer filled for a model that the list says is of another kind, or for a chat model that takes audio, which is charged separately.

## v0.50.0 — 2026-12-26

Paired with Cerea 0.100.0.

- **Going back to 0.49.0** needs no database step: put its files back and run `docker compose up -d --wait`. First change policies that use the new `IT_VAT_CODE_IN_CONTEXT` back to `IT_VAT_CODE`: 0.49.0 does not know the new type and would not hide those numbers. Users who chose it in their own policies must change them too.
- **A second Italian VAT type, for fewer false positives (redaction).** `IT_VAT_CODE` hides 11 digits whose check digit passes, including about one in ten file sizes. The new `IT_VAT_CODE_IN_CONTEXT` hides them only when a word such as "P.IVA", "partita IVA", "codice fiscale" or "VAT" is near them, in their column header or in their field name, or when they follow such a number in a list; a bare VAT number is then sent to the provider. Existing policies do not change: to use the new type, choose it in the policy in place of `IT_VAT_CODE`. It needs the updated redaction service, and field names in tool-call arguments need the updated gateway. No new setting.
- **The opencode setup script installs opencode 2.6.0 (gateway).** It was 2.5.1, the version Cerea 0.100.0 was tested with; the next Cerea release moves to 2.6.0. With 2.6.0 the agent waits at most 10 minutes for a command, even if it asks for more; the command then goes on in the background, and the agent is told when it ends. An opencode already set up changes only when the script is run again with `--install-opencode`.

## v0.49.0 — 2026-12-25

Paired with Cerea 0.99.0.

- **Going back to 0.48.0** needs no database step: put its files back and run `docker compose up -d --wait`.
- **The two text-to-speech settings reach the gateway (standalone `deploy/`).** `GATEWAY_SPEECH__MAX_INPUT_CHARACTERS` and `GATEWAY_SPEECH__TIMEOUT_SECONDS` in `.env` had no effect in 0.48.0's compose file. If you set them there, they take effect when you update.
- **`GET /v1/models` cards say whether a model is public (gateway).** New field `is_public` on every card, also from `GET /v1/models/{name}` and the unauthenticated list: `true` when every user with a group to bill may use the name. An alias reports its own setting, not its target's, and a `my/<name>` model is always `false`. A client can use it to offer only models all users can use. No migration.

## v0.48.0 — 2026-12-24

Paired with Cerea 0.97.0.

- **Going back to 0.47.0 takes a step first.** Migration `0101` is new, and 0.47.0 does not start on the new database. It also cannot read a speech model (`GET /api/admin/models` answers 500) and has no Kokoro provider type, so first delete speech models and aliases, and Kokoro providers, in the console. Users' own ones are listed under *Private providers* and can only be deleted by their owner, who needs the `byok` capability, or with the user. Then run this before you change the version; prices per million characters are lost:

  ```bash
  docker compose stop gateway
  docker compose run --rm migrate alembic -c apps/gateway/alembic.ini downgrade 0100
  ```

  The downgrade refuses, changing nothing, while something is left that 0.47.0 cannot read, and says what: run `docker compose start gateway`, remove it, and repeat. Then put the 0.47.0 files back and run `docker compose up -d --wait`.

- **The opencode setup script installs opencode 2.5.1 (gateway).** It was 1.19.3, so `--install-opencode` on a machine with opencode 1 moves it to opencode 2; the config file is read as is, though with `--key-in-env` a running opencode 2 service may need `opencode service restart`. Text-only models no longer claim image input in opencode 2 (run the script again to refresh existing entries), and a version already installed is no longer reinstalled.
- **Mistral Vibe sessions stay on one target of a routed alias (gateway).** Its `x-affinity` header now counts as a session key, after `x-session-id` and `x-session-affinity`. No new setting.
- **A pinned session is no longer refused when only its target's quota is used up (gateway).** A chat held away from an alias's first choice now goes on to that choice, as a new chat would, when the pinned model's or provider's quota is used up, and is then pinned there. A used-up quota on the first choice still refuses; on a `weighted` alias that is the request's own draw, so a draw that lands on the used-up target is refused. No new setting.
- **Quota refusals are no longer mailed as hidden upstream errors (gateway).** When an alias moves past a used-up quota, administrators no longer get "Upstream errors hidden from users" for it.
- **Text to speech (gateway, console).** New `POST /v1/audio/speech` and `GET /v1/audio/voices`, a `speech` model kind, and a **Kokoro** provider type for Kokoro-FastAPI; other providers with OpenAI's speech route work under their usual type. The text (`input` and `instructions`) goes through the privacy rules, quotas and accounting. Other fields are not forwarded. A WAV reply with no header is refused, one with placeholder lengths gets the real ones, and the file name follows the format that came back. Optional settings: `GATEWAY_SPEECH__MAX_INPUT_CHARACTERS` (default 10000) and `GATEWAY_SPEECH__TIMEOUT_SECONDS` (default 300). See docs/speech.md.
- **Speech can be priced per million characters.** New price field `per_mchar` (migration `0101`), counted on the text sent, spaces included. A speech model needs it or an input token rate; on a paid provider one with no rate is refused (400 `no_speech_price`), and one served through another Pystino needs a typed price, since an audio reply carries no charge.
- **Eden AI text to speech.** Discovery offers its speech models with their price per character (token-priced ones, the Gemini ones, are left out), voices are listed per model, and its stated charge is recorded and, with pass-through billing, billed.
- **Speech screen in the console.** Administrators can synthesize text there with a model they are granted; their default group pays. See docs/console.md.

## v0.47.0 — 2026-12-23

Paired with Cerea 0.96.0.

- The identity provider field `subject_claim` is gone from the database and from the console's API (`GET /api/admin/identity-providers`). Nothing reads it and nothing can set it any more: users are always matched by `sub`, as before. Migration 0100 drops the column; back up first, as for every upgrade. To go back to 0.46.1 without losing data, run this before you change the version (0.46.1 does not start on the new database):

  ```bash
  docker compose stop gateway
  docker compose run --rm migrate alembic -c apps/gateway/alembic.ini downgrade 0099
  ```

  Then put the 0.46.1 files back and run `docker compose up -d --wait`.

- **Many simultaneous requests no longer fail once the database connections run out (gateway).** Each `/v1` request kept a database connection from sign-in until its answer had been sent, and asked for a second one to open its usage row. With the default pool (30 connections per worker), about 60 chat requests arriving together blocked each other and many failed with a 500 after 30 seconds; 30 long answers at once held every connection of a worker. A request now gives its connection back before it waits on a provider, a privacy check, an upload or the identity provider checking its token, and no longer needs two at a time. `GET /v1/pystino/usage` and the users' quota pages had the same problem and are fixed the same way. No new setting.

- With `GATEWAY_TRANSCRIPTION__ALLOWED_UNDER_REDACTION=false`, the refusal of audio now follows the engine switched on or off in the console, for file uploads and live transcription.

- The privacy screens now ask the redaction service for its engines and detectors when it was switched on in the console, instead of saying no redaction service is configured. A detector can also be switched off while redaction itself is off.

- A Pystino with no chat can now delete users who have signed in, and reject those waiting for approval (before: "this deployment's chat is not reachable from the gateway"). Where there is a chat that the gateway cannot call, delete still refuses. The delete dialog no longer mentions a chat that does not exist, and deleting an invitation now closes it. In the API, `erasure_id` and `chat_erasure_done` are `null` when there is no chat, and the delete preview has `has_chat`.

- Trying Pystino with the fake upstream (`deploy/dev/smoke.yml`) no longer needs `PYSTINO_*` in `.env`: the fake upstream now defaults to the same published gateway image as `compose.yaml`, instead of a `local/pystino-gateway:dev` image that did not exist.

## v0.46.1 — 2026-12-22

Paired with Cerea 0.95.1.

- **Users can limit their own quota to a whole provider (console, gateway).** The *Add a quota* dialog has an *Only this provider* choice, for a user's own quota and for one on a key, filled by the new `GET /api/me/limits/providers`: the providers of the models granted to them (not those reached only through an alias). `POST /api/me/limits` now answers 404 for any other provider id. Administrators' quotas are unchanged. No new setting. No migration.

- **The end of a model's reasoning no longer arrives after its answer (gateway).** When the privacy pipeline had replaced something in a streamed chat completion, the last few characters of the reasoning were held back until the end of the reply, so a chat could show a second, tiny thinking block under the answer (for example only "Now respond."). They are now sent before the answer starts. The same goes for text written just before a tool call. No text was lost or left unrestored. No new setting.

- **`deploy/` is now generated from the Cerea deploy kit (ADR 0162).** `compose.yaml`, `.env.example`, `caddy/`, `authelia/`, `tools/pin` and the upstream image lines of `release.env` are written by the kit's `tools/gen-pystino-deploy`, and CI fails if they drift; `release.env` (otherwise), `ci/`, `dev/`, `providers.d/`, `proxy.d/` and `.gitignore` stay hand-kept. Your `.env` and volumes keep working; `git pull` and `docker compose up -d` is the upgrade. **What you will see:** every container is recreated once, Postgres and Valkey included (their images are now named by digest too), so the gateway is briefly down; recreating Authelia signs everyone out of Authelia (it keeps its sessions in memory; its database is sqlite in a volume), so upgrade at a quiet moment; Authelia gains the kit's rate limits and an SMTP/password-reset template (inert unless `SMTP_HOST` and the new `AUTHELIA_RESET_PASSWORD_JWT_SECRET` are both set), and its sign-in page keeps its own look; the proxy answers 404 on `/internal/*`, and a browser that opens an unknown address gets an HTML "Page not found" page with Pystino's mark instead of the gateway's JSON (API paths never get it); the example access modes read `on` (`everyone` still works, as `groups` does for `off`, each with a deprecation warning); new optional variables `DEFAULT_SNI_DIRECTIVE`, `OIDC_SCOPES_JSON`, `GATEWAY_TRANSCRIPT_RETENTION_HOURS` and `EXTRACTOR_*`; `MONGO_IMAGE` in `release.env` is the kit's default (`mongo:8.0.38`, not read by this deployment), and the kit now pins Postgres, Valkey and Mongo by digest, so `pystino release-pin` pins only `CEREA_IMAGE` and `PLAYWRIGHT_IMAGE`; `deploy/pin.py` is replaced by `deploy/tools/pin`. See docs/deployment.md (Upgrading).

## v0.46.0 — 2026-12-22

Paired with Cerea 0.94.1.

- **Responses carry the ledger's request id (gateway).** Metered `/v1` HTTP responses carry `x-pystino-request-id`, the id of their row in the usage ledger, streamed responses included (the realtime WebSocket does not). A client's own `x-request-id` (up to 128 letters, digits and `._:-`) is written to the gateway's log next to it. No new setting.

- **Five background jobs no longer run on two workers at the same time (gateway).** Exchange rates, transcript retention, provider credit notices, directory sync and quota reconciliation take a database lock for each periodic pass. A failing pass is logged with its traceback and the next one still runs. At shutdown a running pass gets up to 10 seconds to finish, within the container's own stop timeout (Docker's default is also 10 seconds). No migration.

- **Eden AI decision models accept `s3://` and `gs://` in the text (gateway).** Eden AI's decisions endpoint refused any System One `state` that contained `s3://` or `gs://` (HTTP 400, "Files must be given as an http(s) URL, a data: URI or a file id from /v3/upload."), because it read the text as a file reference; Cerea's command reviewer hit it on any `aws s3 ...` command. For Eden AI the gateway now sends `state` as `{"text": <string>}` (an object or array state is serialised to JSON text first), which Eden AI reads as plain text; the content is not altered. Other providers are unchanged. Plugins can opt in with the new `DecisionSupport.state_as_text`; the default is the old behaviour. No new setting.

## v0.45.1 — 2026-12-20

Paired with Cerea 0.94.0.

- **The error mode is set on aliases only (gateway, console).** New migration `0099`. A model's page no longer has *Upstream errors*, and a value previously set on a model is cleared by the migration (it is not restored on downgrade). The error mode is now the alias's, then the deployment default (`standard` unless changed on the Routing screen); the attempt limit and breaker settings were already alias-and-default only. A model called directly, and an alias with one target, still show users every error. API: the model `PATCH` no longer reads `route_error_mode` and the admin model response no longer returns it; a client that still sends it is not rejected, the field is ignored. Alias endpoints are unchanged.

## v0.45.0 — 2026-12-20

Paired with Cerea 0.93.0.

- **Eden AI and Melious are marked as routers; routers no longer show a region (gateway).** New migration `0098` sets `kind` to router on providers whose type is Eden AI or Melious and that are still marked provider. Their types now say router, so new providers are created as routers. The built-in catalogue no longer gives Eden AI, Melious, OpenRouter or Cortecs a region or region note, since the location is the upstream's and varies with each setting; a residency rule sees them as unknown, as before for Eden AI, OpenRouter and Cortecs.

## v0.44.0 — 2026-12-19

Paired with Cerea 0.92.0.

- **Console: one place for a user's own usage (console).** *Your usage* is the only page with spend, tokens and the breakdown; Overview keeps the quotas, the groups and the API keys, and links there (it had its own period picker and a second copy of the table). One *Group by* control (model, provider, group, API key) drives both the daily chart and the table, so they cannot disagree; the chart's separate selector, and the table's *By day* and *Total only*, are gone (the chart is by day and the tiles are the total). The table gains a *Share* column, the image, audio and search columns show only when the period has such usage, and the caveats sit under the table instead of above the figures. `GET /api/me/reports/usage` accepts `split_by=api_key`, which the admin report already did. No new setting.

- **Refresh prices from the provider (gateway, console).** On the Providers screen a provider's row menu has *Refresh prices*, and a model's page has *Refresh price from provider*. Each reads what the provider publishes now (its own figures only, no community file), lists the models whose price differs, and on confirm appends a new price from that moment, so requests already recorded keep their rate. Models whose price is unchanged, that the provider no longer lists, or that it lists without a price are left alone. API: `GET` (preview, writes nothing) and `POST /api/admin/providers/{id}/price-refresh` (optional `model_ids`). No new setting, no migration.

- **Eden AI can bill from the cost it reports (gateway).** Eden AI puts a top-level `cost` (USD) beside `usage`, on a whole response and on the last stream chunk. The gateway now reads it, so a provider on the *Eden AI* type can be set to *the provider's reported cost* (pass-through); USD converts at the day's rate like other USD figures. The default stays our own prices, and Eden AI's figure is removed from responses as other providers' are. Checked against a sandbox key whose mock model answered `0`: the field and its place are confirmed, the real amounts, rounding and any Eden AI fee in it are not. No new setting.

- **An administrator can mark a provider healthy; the out-of-credit mail says what was refused (gateway, console).** On the Providers screen, a provider marked *Out of credit* has a *Mark healthy* action (`POST /api/admin/providers/{id}/mark-healthy`, audit-logged) that clears the mark at once, instead of waiting for a probe to succeed. A refusal for one model's own subscription at the provider (a Mistral route through a router, say) marks the whole provider; the mail no longer says the account "has no credit left" but names the refused model and quotes the provider's answer, and points to *Mark healthy*. The tooltips say "a billing reason" for the same cause. No new setting, no migration.

- **Failover, attempts and the circuit breaker are configurable; administrators are mailed about hidden errors (gateway, console).** New migration `0097`. A deployment default (Routing screen, *Failover defaults*; `GET`/`PATCH /api/admin/routing/settings`) and a per-alias override set how an alias with several targets treats an upstream error (`standard`, as today: provider-side failures and credit or credential refusals move to the next target and other 4xx are shown; `passthrough`: every upstream answer is shown; `all`: every error status moves on), how many targets are tried (3), and the breaker's failure count (3), cool-down (30 s) and first-byte limit (300 s). A model can also set the error mode, for when it is a target of an alias that sets none. The defaults are today's behaviour, so nothing changes until a value is edited. A model on its own and an alias with one target always show users every error. When routing hides an error, administrators get a mail, at most once an hour per model (in memory per gateway process; none if mail is not configured). See *Model aliases*, "Configuring failover and the breaker".

## v0.43.0 — 2026-12-19

Paired with Cerea 0.91.1.

- **Console: users set quotas on themselves and on their own API keys (ADR 0148, backlog P54).** On the Overview page, the Quotas card has "Add a quota"; a user's own quotas are marked "Yours" and can have their limit changed or be deleted. Each active API key has a "Quotas" action that lists the quotas on that key (marking which an administrator set) and adds one. Fields: what to limit, period (rolling or calendar), limit, optional model by name. `POST /api/me/limits` also accepts `model_name`, for clients that hold no model id. No new setting.

- **Settings is four tabs, and Web search starts with its backends (console).** Settings: *Sign-in*, *Capabilities*, *Email*, *About this server*; the tab is in the address (`?tab=`). The capability defaults and the Groups screen now link to each other, the Groups screen folds its identity-provider paragraph under *How groups from your identity provider arrive*, and the Email card says it is set by the server's environment. Web search shows only the backend list and *Add backend* until a backend exists; prices, who may search and the per-group backend appear after the first one.

- **Usage shows the totals first and has one breakdown control (console).** The spend, request and measured figures come before the filters, and the chart follows the breakdown chosen for the table, so the two cannot disagree. For a breakdown the chart cannot show (by day, by API key, total) it keeps its own selector.

- **Alias and quota-rule forms read in order (console).** The alias form shows *Kind* only once a target is chosen, and keeps session stickiness under *More options*. The quota-rule form asks who it is for, then what is limited and how much, then how long, and keeps the provider and model filter under *Only for one provider or model*. The fields are the same.

- **The model page has one Save and ticks the usual capabilities for the kind (console).** The display name is saved with the rest of the page, not on its own. Choosing a kind such as transcription ticks what it usually accepts and produces (audio in, text out), unless those boxes were already edited; the input and output types are folded away while they match the kind. On a wide screen the page uses two columns: name and capabilities beside price history and access.

- **Console wording and layout (console).** One name per screen: the sidebar's *Usage* opens a page titled *Usage* (it said *Reports*), and the first page is *Summary* (it said *Administration*). The *People* group of the sidebar is *Access*, and copy that said people or person for users says users (Users, Groups, Settings, Quotas, the request log's filter). The summary strip under a header is a neutral line instead of a blue block on every screen, and takes the warning tint only when something needs a look: a provider switched off or with unpriced models, a quota over or near its limit. Quota usage no longer shares an icon with Requests. On *Privacy › Pipelines* the "Privacy is off" banner is gone because the master switch right under it says the same and turns red; the other Privacy tabs keep the banner. Add provider: space between a field's hint and the next label, no "none" placeholder in *Model name prefix*, and the order name, provider, address, key, then prefix and description. No new setting.
- **The console's first page lists what needs a look, and Quotas is one screen with three tabs (console).** *Summary* (the page the administration sidebar opens on) no longer repeats the sidebar as cards. It lists the open problems, most urgent first, each linking to the screen that fixes it: privacy off, no sign-in provider, quotas at their limit or over 80% used, providers out of credit or switched off, models with no price, quota counters that differ from the ledger, users waiting for approval; or says nothing needs a look. A check that could not be read is reported as such and never counted as clear. *Quota usage* is no longer a separate screen: **Quotas** has the tabs *Rules*, *Usage and resets* (the old Quota usage, where quotas are reset) and *Health* (counters against the ledger, with Reconcile, which was a panel under the rules). `/admin/quota-usage` and `/admin/quota-usage/{id}` redirect to the new addresses `/admin/quotas/usage` and `/admin/quotas/usage/{id}`. No gateway change, no new setting.
- **Importing a model: set its kind, and find the self-hosted types (console and gateway).** The import list (Models, *Discover from providers*) shows a **Kind** box on each ticked row, set to what discovery found, and a *Set the kind of all selected models* box; the price fields follow the chosen kind (a speech model is asked for a price per minute, not per token), and the model is created as that kind. The import request takes an optional `kind` per model (`POST /api/admin/models/import`); a decision model on a provider type without decision support is refused for that model alone, as on the model form. The price form on a row is shorter: input and output side by side, cache rates and the currency behind *More price options*, "per million tokens" spelled out, and one line saying a price is needed instead of a red "required" under every empty box. When a provider's type is not a self-hosted one and its models have no price, the list says its models would import free as vLLM, SGLang or llama.cpp. Add provider groups its types as *Your own server (no price list)* and *Hosted services*, and the generic type says where a server of your own belongs. No new setting.

- **Users can set quotas on themselves and on their own API keys (gateway, ADR 0148, backlog P54).** The same options as an administrator's quota (metric, rolling window or calendar period, optional provider or model), applying only to the user or to one key. They add to the administrators' rules, so they can only tighten, never loosen. `POST /api/me/limits` (with `api_key_id` for a key), `PATCH` and `DELETE /api/me/limits/{id}`, `GET /api/me/keys/{id}/limits`; new column `limit_rules.self_imposed` (migration 0096); at most 20 per user; no new setting. Deleting a key or a user deletes their own quotas. The console part follows the Quotas page rework. See *Accounting and quotas*, "Quotas users set on themselves".

- **A quota scoped to an API key is now enforced (gateway, bug fix).** Rules with scope `api_key` were stored and listed but the request never named its key to the quota engine, so they never refused anything. If your deployment has such a rule, it starts to apply with this change.

- **API keys can expire in 1 or 7 days (console).** The key-creation dialog offers "In 1 day" and "In 7 days" next to the existing 30, 90 and 365 days. The API already accepted any number of days from 1; no new setting.

- **A failing target of a routed alias is skipped for a while (gateway, console, backlog P36).** An alias with several targets used to try a dead target first on every request, and waited indefinitely on one that accepted the connection and never answered. Now a target that fails three times in a row (connection error, timeout, 5xx, or a stream with no first byte within a built-in limit) is skipped for 30 seconds, then one request is let through to test it. If every target is down they are all still tried. Streams already running are never cut, direct calls and single-target aliases are unaffected, and there is no new setting. The state is in memory per gateway process. The Routing screen marks a skipped target, the alias API carries `breaker_state` on each target, and `/metrics` has `pystino_route_target_down` and `pystino_route_breaker_transitions_total`. The first-byte limit is 300 seconds, set from Qwen4's measured time to first token (a prompt at the 409,600-token context takes about 2 minutes to the first byte, more behind other large prompts). See *Model aliases*, "A target that keeps failing".
- **The provider's own request id is stored on every usage row (gateway, P52 step 1).** New nullable column `usage_records.provider_request_id` (migration 0095): the response `id` the provider sent (`chatcmpl-…`, `msg_…`, `resp_…`, an OpenRouter generation id), or, when the body has none, the `request-id` / `x-request-id` response header (our own id echoed back is ignored). It is what a provider's bill or logs can be matched on in a later reconciliation. Null for older rows and for providers that send no id. Not shown in the console, the API or the CSV export, and no new setting. A Melious provider is also sent our request id as `request_id` in the chat-completions body (a value the caller set is kept), so Melious's logs carry the id of the ledger row.

## v0.42.0 — 2026-12-18

Paired with Cerea 0.90.1.

- **Decision models on a yes/no model you run (gateway).** A provider with no Decisions API can serve a `decision` model when the model is a judge (IBM Granite Guardian 4.x, Qwen3Guard, any model that answers yes or no): `POST /v1/decisions` and `/v1/systemone` ask each `predicate` question as a chat completion in the model's judging format (Granite Guardian's criteria and scoring schema when the upstream name contains `granite-guardian-4`, a plain prompt otherwise) with logprobs, and return P(yes) against P(no) as the probability. Every OpenAI-compatible provider type can do it, with no setting: add the model as kind Decision. `choice` and `score` questions are refused (400). Metered by the tokens of all the completions. See *Decision models*, "A yes/no model you run yourself".
- **Live transcription from a vLLM or an OpenAI upstream (gateway).** `GET /v1/realtime?intent=transcription` can now serve a model on a `vllm` provider (translating vLLM's own live protocol, as run by Voxtral Mini 4B Realtime; 24 kHz sessions are resampled to the 16 kHz vLLM takes) or an `openai` provider (passed through, written from OpenAI's guide and not run against OpenAI). The administrator marks the model live-capable by giving it the `realtime_transcription` feature, honoured on those two provider types only; no setting. See *Gateway*, "Streaming transcription".

## v0.41.0 — 2026-12-18

Paired with Cerea 0.89.1.

- **Streaming transcription: `GET /v1/realtime?intent=transcription` (gateway, ADR 0146).** Live speech to text over a WebSocket that follows OpenAI's Realtime transcription contract (`session.update`, `input_audio_buffer.append` / `commit` / `clear`, `conversation.item.input_audio_transcription.delta` / `.completed` / `.failed`, `error`), with the same credentials, access groups and privacy rules as the file route. Only models whose upstream has a native live mode are offered, no emulation: Mistral's realtime Voxtral models (the gateway translates Mistral's live socket) and models another Pystino lists as live (the session is passed through, and the upstream's reported cost is billed). `GET /v1/models` marks them with `realtime_transcription` in `supported_features`, computed from the provider's plugin; any other transcription model is refused at the upgrade with a 409 (`realtime_transcription_unavailable`) saying to use `/v1/audio/transcriptions`. One `usage_records` row per session (new `api_surface` value `transcription_realtime`, no migration needed), billed on the audio received, with the first 60 s reserved against cost caps before the socket opens and top-ups as it goes. Limits are constants: 30 minutes, 30 s idle, audio at most about 2x real time, a bounded buffer with back-pressure, three sessions per user. No new settings. New dependency declared: `websockets` (already installed through `uvicorn[standard]`). See *Gateway*, "Streaming transcription".

## v0.40.0 — 2026-12-17

Paired with Cerea 0.88.0.

- **Pystino as an upstream of Pystino (gateway, console).** Another Pystino gateway is a built-in catalogue entry of the OpenAI-compatible type (`pystino`), and its models now arrive whole. Discovery used to read a listing with no prices as bare ids, so a model imported with a typed price got no features (and the chat refused tools for it). The modalities, features, kind and limits of every listed model are now kept, for any OpenAI-compatible server, and a Pystino listing also brings its display name, description, reasoning efforts and input cap (recognised from the listing, so a provider seeded from `GATEWAY_UPSTREAM__*` needs no setting). The model page's probe button on a Pystino provider is *Update from the other gateway*: it proposes what changed upstream, you review and save. The other gateway's list carries no prices, and none is needed: see the next entry. See *Provider catalogue*.
- **A gateway reports what it charged; a downstream Pystino bills from it (gateway, console).** Every response to an authenticated caller now carries `usage.cost` (a number) and `usage.cost_currency` (an ISO code): the caller's own charge, the figure on the request's ledger row, in the billing currency. It is on chat (the body, or the final usage chunk of a stream when the client asked for usage), embeddings, images, transcription (JSON forms), rerank, search, decisions, non-streaming Responses and Messages, and in `usage_info` on OCR. It is only the caller's charge: a request that is refused, unpriced or on the caller's own key reports none, and any cost the gateway's own provider reported (`usage.cost`, `usage.cost_details`, Melious's `billing_cost`) is no longer passed through to the caller (the ledger still keeps it). The `pystino` plugin reads it as the provider-reported cost, so a Pystino upstream is billed from what that gateway charged (cost source *provider reported*; another currency converted at the day's rate), and is the default billing for a new provider of that type. A model imports from it with no price; a price typed anyway is only the fallback for a response that reports no cost. The console says on the row that the cost comes from the other gateway, and the Models screen no longer flags such a model as needing a price. Compatible: clients that ignore unknown usage fields need no change. A provider seeded from `GATEWAY_UPSTREAM__*` names no plugin and keeps billing from prices until its type is set to Pystino. See *Provider catalogue*, "Pystino as an upstream", and *Gateway*, "The charge on a response".
- **Fix: a cost cap refuses a request it cannot afford (gateway, P50).** Admission compared only what the window already held with the limit, so a cap with less headroom than one request's minimum (a EUR 0.007 search with EUR 0.001 left, or a prompt dearer than the room left) still admitted it. A request is now also refused by a cost cap when the headroom is below its minimum (prompt or estimated input, at least the per-request price) for chat, responses, messages, embeddings, search, OCR, transcription and images, under group, per-member and per-user rules, rolling or calendar. The documented bounded overshoot (a request admitted below the cap may exceed it by its own usage) is unchanged.
- **Internal: the admin routes are split by section (gateway).** `routers/admin.py` is now an assembler over one module per section (providers, models, groups, quotas, users, identity, reports, redaction) plus shared helpers. Same paths, methods, responses and OpenAPI document: no change for operators.
- **Users API: no chat flags without a chat (gateway).** With `GATEWAY_CHAT__ENABLED` false, the users listing and the single-user responses report `code_agents_allowed` and `local_connectors_allowed` as null, as `/v1/me` and the console already did. With a chat nothing changes. The fields were already nullable, so the console's types are unchanged.

## v0.39.0 — 2026-12-15

Paired with Cerea 0.87.1.

- **Quota: what running requests hold, a sweep of abandoned requests, realistic reservations (gateway, console).** Admission records what each request reserved (migration `0093`, nullable columns on `usage_records`). Quota health shows *Reserved by running requests* and its drift excludes it; the quota bar draws the reserved part as a hatched segment after what was spent, and the limits APIs carry `reserved` beside `current_value`. Requests still in progress after 60 minutes are finalised every 15 minutes as `client_disconnected` with `error_code=abandoned`, an estimated cost, and their reservation released (audited as `quota.sweep.abandoned`). A request now reserves its prompt plus the model's typical completion (p90 of recent requests, at most `max_tokens`) instead of the whole `max_tokens`; the cap can be passed by a bounded amount, documented in *Accounting and quotas*. Counters reconcile with the ledger automatically every 4 hours. Nothing to configure.
- **Aborted streams settle before the upstream closes (gateway).** A client that disconnects mid-stream no longer leaves its usage row unsettled.
- **Melious's own cost is read (gateway).** Melious reports the cost it settled in `billing_cost.credits` (EUR) on chat, embeddings and rerank, streamed or not. The gateway now records it as the provider-reported cost, and a Melious provider can be set to the *provider reported* billing mode to bill from it, falling back to the configured prices when a response carries none. The default billing mode is unchanged (own prices).
- **A provider that is out of credit is marked, skipped and announced.** When an upstream answers a billing refusal (HTTP 402, "Insufficient Balance", `insufficient_quota`, "credit balance is too low"), the provider is marked out of credit: aliases skip it except for one probe every ten minutes, a successful request clears it, the console shows an *Out of credit* badge on the provider and its models, and administrators are mailed once per incident. The error sent to the client is unchanged. Migration `0094` adds three nullable columns to `providers`; nothing to configure.
- **Reports say what the provider comparison does not cover, and where days are cut.** Each provider's reconciliation entry now carries a coverage line: requests and cost compared, and requests not compared split by reason (still in progress, upstream error, no usage report, estimated after the client disconnected, priced from the catalogue). New nullable fields on `reconciliation[]`: `not_compared`, `not_compared_requests`, `not_compared_cost`, `coverage`; the sentence is also in the report's notes, and the CSV gets a second block under the totals. `period.days_cut` ("Days are cut at 00:00 Europe/Rome (UTC+01:00 ...)") is new on every report, shown in the console headers and as a `days_cut` CSV column. No new setting: all reports already cut days in `GATEWAY_BILLING_TIMEZONE` (default `Europe/Rome`); set it to `UTC` to match providers' dashboards day by day.

## v0.38.1 — 2026-12-12

Paired with Cerea 0.82.0.

- **The console takes the shared design tokens (console).** Pystino's console and Cerea's chat share one `tokens.css`; this adopts the version Cerea 0.82.0 shipped. Corners are one step smaller (6, 8 and 12 px), the two shadows are softer, a hovered or open row is a step of grey instead of a blue wash (the open page in the sidebar, menu and button hovers), and the faint text grey is a little darker for contrast (`#6b6b6b`, AA on every ground). The sidebar's section labels are sentence case, not tracked capitals. Notices and toasts no longer carry a coloured bar down the edge: a warning or error notice keeps its tinted fill, text and hairline, and a toast shows a small status dot. Text sizes, page layout and behaviour are unchanged.

## v0.38.0 — 2026-12-10

Paired with Cerea 0.80.1.

- **A model declares the reasoning efforts it accepts.** vLLM and most other upstreams do not say which `reasoning_effort` values they take, so a client offered levels the model refused (Cerea's Effort menu offered Medium on a Qwen4 that takes `xhigh`, `high`, `low` and `off`, and the chat failed with a 400). A model's page now has *Reasoning efforts the model accepts* (a comma-separated list from `off`, `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`; blank means unknown), and `GET /v1/models` cards carry it as `reasoning_efforts` (a list, or null when nobody has declared it; an alias shows its target's). A model's default reasoning effort must be one of the declared efforts (`off` and `none` count as one): a change that breaks this is refused with `default_effort_not_declared`. The gateway itself does not filter requests by it. Migration `0092` adds a nullable column; nothing changes for a model with none declared. **Cerea:** a Cerea that reads the field (the release after 0.80) shows only the declared levels; an older Cerea ignores it and works as before.

## v0.37.0 — 2026-12-05

Paired with Cerea 0.75.0.

- **Eden AI search engines are separate search models.** Eden needs an engine named on every search and the engines differ in price (0.00075 to 0.01 USD a request), but only one anchor model existed and callers chose the engine per request with `vendor.engine`, so an administrator could neither limit nor price engines. Each engine is now its own search model: *Discover from providers* lists an Eden search provider's six engines with Eden's published price per request (from `GET /v3/search/models`, dated hints if it cannot be read) and importing creates the model and records its per-request price as a tier named after the engine; you grant each model like any search backend and the group's search policy decides the engine. The ledger prices each request at its engine's price and a cost limit reserves it. **`vendor.engine` is no longer read**: a request carrying it runs the model's engine and the answer's `warnings` say it was ignored; the model card's `vendor_fields` for Eden no longer lists `engine` and lists `country` only for the engines that take it. The passthrough (`POST /v1/search/{model}`) fills in the model's engine and refuses a body naming another (400 `search_engine_not_granted`). Existing Eden providers keep working unchanged: their single model runs `linkup` at the backend-wide price. API additions: `per_search` on discovered models, `offers_search_models` on provider plugins.
- **No alias rows on the Models screen (console).** Aliases are names, not models of a provider; they looked like models of their target's provider and inflated the tab counts. They are edited on the Routing tab, which a line under the title links to when there are any.

- **Discover from providers shows each model's price in its own units, on two lines (console).** The single *Price* column read `$0.00 / $0.00` for a transcription model priced per minute. Each model is now an entry of two lines: tick box, name, upstream id, capabilities and context on the first; its whole price on the second, in the units its kind is metered on (*In / Out / Cache read / Cache write* per Mtok, *Per minute*, *Per page*, *Per image*, *Per extra megapixel*), by the same rule as the Models screen's price cells. A model with no price in its unit shows *No price yet*, not `$0.00`. The entries stack without sideways scroll on a phone. `GET /api/admin/models/discover` rows now carry `cache_read_per_mtok` and `cache_write_per_mtok` where the provider publishes them (additive).

## v0.36.1 — 2026-12-04

Paired with Cerea 0.72.0.

- **Search in Discover from providers (console).** The dialog has a search box (every word must match the model id or name, case-insensitive; `/` and `-` match naturally), kind chips with counts, an "N of M shown" line and a *Show only selected* switch, for providers such as Eden AI that list dozens or hundreds of models. Filtering is client-side over the list already loaded: ticked models and manually typed prices survive it, and **Import** sends every ticked model, shown or not. *Select all shown* ticks only the visible rows that can be imported. Esc clears the search. No API change.

## v0.36.0 — 2026-12-04

Paired with Cerea 0.71.0.

- **Models screen rebuilt for readability (console).** One tab per kind with counts (and an amber count of models needing a price; the tab is kept in the URL), prices in the kind's unit (per Mtok, per minute, per page, per image) with a *no price* chip or *Free (self-hosted)*, one status per row (*Active*, *Needs a price*, *Provider off*, *Inactive*) with the reason as its tooltip, access in its own column, rows grouped by provider (collapsible; `local`, `EU`, `router` tags), capability icons, aliases listed as `alias → target (provider)`, and provider, status and *Local only* filters. Counts and filters are the server's, over the whole catalogue: `GET /api/admin/models` takes `kind`, `status`, `local` and `catalogue`, and answers with per-kind `counts` beside the page (a call without them returns what it did before). On a phone the rows stack instead of scrolling sideways. **Discover from providers** is the primary button and **Add model manually** the secondary. The provider form's *Model name prefix* now previews the resulting model name and says it is used exactly as typed.
- **Eden AI OCR and decisions (follow-up to the Eden AI provider).** `POST /v1/ocr` can be served by an Eden AI async OCR engine (`ocr/ocr_async/{provider}[/{model}]`): the plugin translates Pystino's request (an `https` link, or a `data:` URI uploaded first) into an Eden AI job, polls it for up to 120 s, and answers in the one OCR shape, with `pages_processed` taken from Eden AI's `number_of_pages`. `pages` is refused (Eden AI has no page selection), a job past the deadline is a 504, and Eden AI errors arrive in the OpenAI error shape. Discovery lists the engines priced per page. Eden AI's decision models (System One at `/v3/alpha/decisions`, alpha) are served on `/v1/systemone` and `/v1/decisions`, listed with kind Decision, billed on input tokens; `routing` and `fallbacks` are refused. Checked live on 2026-12-03: an async OCR job and a System One decision call. Model cards in `GET /v1/models` gain an `ocr` field: `{"page_selection": bool}` on an OCR model (false for Eden AI OCR and the built-in extractor, which cannot select pages; true for providers that forward `pages`), `null` on every other kind. A client reads it and asks for the whole document once instead of taking the `pages_not_supported` refusal. The console's generated API types are updated.
- **One search API (ADR 0136; follow-up release).** `POST /v1/search` now takes `model` (the old `backend` still works), `include_text`, `freshness` (`day|week|month|year`), `language`, `include_domains`, `exclude_domains` and a `vendor` object, and answers `{results, model, backend, usage, warnings, vendor?}` with optional `text`, `published_at` and `score` per result. Each backend plugin translates what it can; anything it cannot honour is named in `warnings`, never dropped silently. Linkup and Exa gained translations; **Eden AI search** (`edenai_search`, any of its engines by `vendor.engine`) is a new backend. Page text records the ledger tier `text`, so Exa's extra charge can be priced. The verbatim passthrough `POST /v1/search/{backend}` is unchanged. A search backend's card on `GET /v1/models?include=search` now carries `search: {unified, options, vendor_fields}`, so a client reads what the route does with each backend instead of probing for a 400. See [Web search](search.md).
- **Changed (search errors):** a vendor refusal on `POST /v1/search` is now one envelope (`{"error": {"message", "type": "search_backend_error", "code", "backend", "vendor_status"}}`), with the vendor's own HTTP status in the ledger. A payment challenge (x402) is `402 payment_required`, a rejected key is a `502`, a rejected option is a `400`. The passthrough still returns the vendor's error verbatim.
- **Self-hosted models import free, and discovery reads a model's task.** A provider that is a server you run (vLLM, SGLang, llama.cpp, speaches) imports its models with every unit an explicit 0, recorded as *self-hosted default*, so a local transcription or OCR model is served without typing a price; a unit left blank on such a model's price is stored as 0 too. Paid providers are unchanged: a missing rate is still refused (ADR 0008 amendment). Discovery reads a model list's `task` field where the server gives one (`automatic-speech-recognition` is transcription, `feature-extraction` embedding, and so on), and does not offer models whose task Pystino has no route for (such as `voice-activity-detection`).

## v0.35.0 — 2026-12-03

Paired with Cerea 0.70.1.

- **Eden AI as a provider.** A built-in catalogue entry (`https://api.edenai.run/v3`, region `various`, retention `various`, with the EU host `https://api.eu.edenai.run/v3` offered as an endpoint choice) and a small `edenai` plugin on the OpenAI-compatible protocol. Discovery reads chat, embedding and transcription models, their limits, features and USD prices from Eden AI's public model lists (per token, converted to per million). Discovery offers pinned `provider/model` ids priced exactly; bare names and `~` aliases only with `?routed=true` on the catalogue URL, priced at the highest of their endpoints' rates. Billing is from the configured prices. Written from Eden AI's documentation without an account key: streamed usage and the `cost` field it advertises are unverified, and the entry says so.

## v0.34.1 — 2026-11-26

Paired with Cerea 0.65.0.

- Fix (redaction): GitLab's routable tokens (`glpat-<payload>.01.<suffix>`) were only partly redacted: the **GITLAB_TOKEN** template stopped at the first dot and the tail of the token stayed in the text. The template now matches the whole token, for every documented GitLab prefix (`glpat`, `gldt`, `glrt`, `glptt`, `glft`, `glimt`, `gloas`, `glcbt`, `glsoat`, `glffct`, `glagent`), and leaves a sentence-ending period outside the match. Templates are copied into a policy when added, so migration `0091` rewrites stored patterns (administrator policies and users' own policies) whose regex equals the old template exactly; an edited expression is left alone. The downgrade restores the old expression on the entries holding the new one.

## v0.34.0 — 2026-11-22

Paired with Cerea 0.61.2.

- Fix (routed aliases): a quota rule naming a later target's model no longer crashes the failover to it (`MissingGreenlet` while pricing the next attempt); the rule load refreshed that model and dropped its prices.
- **Quotas per provider or model.** Any quota rule can now be limited to one provider, one model, or a model of a provider: "OpenAI at most €500 a month" for everyone, "Research at most €200 a month on Anthropic", "each user at most €20 a month on Anthropic", a key's share of one model. It is the same quota system and the same console page: the rule editor has **Provider** and **Model** pickers and the list shows the filter ("on Anthropic"). Every scope and "applies to" works with it; a rule with neither is unchanged. Only requests **served** by that provider or model count, so a request sent to an alias counts for the provider of the target it was routed to. When the limit is reached the request is **refused** with a `429 quota_exceeded` that names the provider or model ("... per month on Anthropic exceeded") with the usual `retry-after`; it is never moved to another provider: when an alias's **first** target is capped the alias is refused, not routed on (after an earlier target already failed upstream, a capped later target is skipped for the next one; a limit with no filter keeps the alias's failover as before). Usage on a member's own key is not counted and not blocked. The ledger row now records the provider that served it (`usage_records.provider_id`), so repointing or deleting a model never moves or loses a provider's spend; a rule on a model stores the model alone. Deleting a model or provider that a rule names is refused (409, listing the rules). A provider or model filter is refused on search-count limits and on search backends and tiers (a built-in search is recorded on the language model's request, so a provider limit includes its search surcharge). New fields on `POST/GET /api/admin/limits`: `provider_id`, `model_id` (and `provider_name`, `model_name` in responses, also on `/api/me/limits`, `/v1/pystino/usage` and Quota usage); the filter cannot be edited after creation. Migration `0089` adds the two columns and `usage_records.provider_id` (backfilled from each row's model's current provider, best effort for history); its foreign key and one-statement backfill block inserts into the ledger until the migration commits, so run it in a quiet moment on a large ledger. Migration `0090` builds the two ledger indexes, CONCURRENTLY on PostgreSQL (an invalid leftover from an interrupted build is dropped and rebuilt, and a failed build leaves 0089 applied); the `0089` downgrade refuses while a rule with a filter exists. See [Accounting and quotas](accounting-and-quotas.md#limiting-a-rule-to-one-provider-or-one-model).
- Fix (provider quotas): deleting a search backend whose provider or tier a quota rule names is a readable 409, not a 500; a refusal names a model by its `name`, as the console does; the duplicate-rule 409 mentions provider and model; and a provider or model cap on a later alias target no longer ends the alias after an earlier target failed upstream (only a refusal on the first attempt is final).
- **`GET /metrics`, Prometheus text format, off by default.** It reports concurrent requests per API surface, distinct active users and keys over 5 and 15 minutes (counted without keeping who they are), requests by outcome, latency and time to first token, upstream errors, route failovers, tokens, cost, quota refusals, privacy actions, search and OCR volume, database pool use and whether Valkey and the redaction service answer. Set `GATEWAY_METRICS__ENABLED=true` and a `GATEWAY_METRICS__TOKEN` of at least 16 characters; enabling it without a token stops the gateway at startup. Scrape with `Authorization: Bearer <token>`. The proxy answers 404 for `/metrics` (this changes `deploy/caddy/`, so the proxy container is recreated on the next `up`); scrape `127.0.0.1:${GATEWAY_PORT}` or the compose network. With several workers the figures are merged per container (`prometheus_client` multiprocess mode, its directory emptied at every start). `pystino_valkey_up` and `pystino_redaction_service_up` exist only where Valkey or the redaction service is configured; a worker killed without cleanup has its gauge files removed at the next scrape; refusals the ledger has no row for (`privacy_undecidable`, `quota_unavailable`) are counted as requests. No user, address, key, prompt or file name is ever a label or a value. See [Metrics](metrics.md).

## v0.33.6 — 2026-11-20

Paired with Cerea 0.60.4.

- **Read pipelines no longer redact the extracted text; chat and embedding pipelines still redact it before it reaches a model or an index.** Existing read rules lose their "Redact with" (policies, mode and overrides) and keep their conditions and reader choice; migration `0088` logs each one (`read rules 0088: ...`) and writes an audit entry per rule (actor "system migration", action `privacy_pipeline.read_redaction_dropped`) naming the rule and the policies dropped. Saving a read rule that names policies, a mode or overrides is now a 422 (administrator and user API); content pipelines are unchanged. The console's read-rule editor has no "Redact with" control. The migration cannot be undone: the downgrade refuses unless `PYSTINO_ALLOW_LOSSY_DOWNGRADE=1`, and restores nothing. A deployment-wide redaction policy still screens `/v1/ocr` responses.

- **"What users may add" is a list to tick, not a comma-separated text field.** Privacy > Detectors lists the entity types the installed detectors support, by detector, with search, and "any type" is an explicit choice (an empty list means none). Saving a type no detector supports (a typo) is refused with a 422 naming it; a type already stored that no detector supports keeps loading, is marked as unknown in the console and logged as a warning, and goes when you remove it. `GET /api/admin/privacy/settings` reports these as `unknown_entity_types`; `GET /api/admin/privacy/options` gains `supported_groups`. When the redaction service cannot be reached nothing can be checked and the list is saved as given.

## v0.33.5 — 2026-11-19

Paired with Cerea 0.59.1.

- **The document reader accepts files up to 32 MiB (was 25 MB).** Cerea takes chat attachments up to 30 MB, so a 25-30 MB PDF or Office file failed with `too_large`. Set `EXTRACTOR_MAX_BYTES` (bytes) to change it; the gateway's 64 MiB `/v1` body limit still applies.

## v0.33.4 — 2026-11-16

Paired with Cerea 0.54.0.

- **Self-hosted servers: vLLM, SGLang and llama.cpp are catalogue entries.** Pick one under Provider, type your server's address and, if it has one, a key. Models import free of charge. Each entry lists the flags the server needs for tools and reasoning. They are OpenAI-compatible entries, not new provider types.
- **A server probe when you list, import or refresh such a provider's models.** One identity request and one tiny tool call per model, on your own server, unmetered. It proposes the context window (llama.cpp: per slot), tool and reasoning support and text input, and warns when the server's tool-call parser is missing, naming the flag. It never overwrites values you set. New: **Check the server** on a model's page; `POST /api/admin/models/{id}/probe`; `warnings` and `server` on discovery and import results.
- **A default reasoning effort per model** (migration 0087). Set it on the model's page; `/v1/models` shows it as `default_reasoning_effort`, and the gateway applies it to chat completions that name no effort, so every client gets it. For SGLang serving DeepSeek V4 an effort also switches thinking on (`none` switches it off); the effort is passed through unchanged.
- **Accounting:** llama.cpp's `timings.cache_n` is read as cached prompt tokens when `usage` reports none.

## v0.33.3 — 2026-11-16

Paired with Cerea 0.53.1.

- **Console: the switch between the user and admin views is now in the top bar, beside your name.** A "User | Admin" pair for administrators, with the current view highlighted; it goes to the same screen in the other view when there is one. It replaces the link at the bottom of the sidebar.
- **A fresh deployment no longer gets a placeholder provider.** Migration 0003 used to create a `default` provider pointing at `https://api.cortecs.ai/v1` whenever `GATEWAY_UPSTREAM__BASE_URL` was unset, and the setting itself defaulted to that URL. Now with no base URL a fresh database has no provider and no models; add one from the catalogue in the console (the Cortecs entry is still there). Setting `GATEWAY_UPSTREAM__BASE_URL` still seeds `default`, and upgrading a database that already has models keeps working. Existing providers are never touched. `deploy/compose.yaml` and `deploy/.env.example` default to empty, and `gateway seed` now asks for a base URL.

## v0.33.2 — 2026-11-11

Paired with Cerea 0.49.1.

- **Chat on an Anthropic provider: a client's one-hour `cache_control` no longer sits after our five-minute ones.** Anthropic requires a one-hour cache entry to appear before any five-minute entry, and the prompt order is tools, system, messages. Automatic breakpoints carry no TTL when the client wrote any, so a client's `"ttl": "1h"` on the system prompt followed the automatic one on the last tool, and one on a message followed those and the system one too. Automatic breakpoints that have a client's one-hour breakpoint after them now take the hour as well (it costs nothing more: a request is billed one-hour writes up to its last one-hour breakpoint whichever breakpoint wrote them); the client's own are never changed and the rest stay five-minute. Found by new tests of the prompt prefix across a tool loop, redaction included (`test_anthropic_cache_prefix.py`), and a live tool-loop check (`test_anthropic_chat_live.py::test_5`, needs `ANTHROPIC_API_KEY`).

## v0.33.1 — 2026-11-11

Paired with Cerea 0.49.0.

- **The system note no longer lets a model misread a `#TOKEN#` stand-in.** A model counted only the characters between the `#` signs and told a user their 16-character code had 14, and judged the token's structure as if it were the real value. The same-length sentence now says the whole token, both `#` signs included, is exactly as long as the real value and is not the real value (do not check or comment on its format, letters, digits or check characters), and the restorable and hidden notes tell the model not to validate stand-ins (format, check digits, plausibility). The note is still a pure function of the policy and the restore settings, appended at the end of the system content, and it now follows every hiding rule in scope for the request (who and target), whether or not a rule's conditions matched this turn, so a conditional rule ("finds 2 or more") no longer makes the note come and go and the prompt cache holds within a conversation. Redaction itself is unchanged: matched rules only.

## v0.33.0 — 2026-11-10

Paired with Cerea 0.48.1.

- **Privacy rules model v2 (ADR 0114): "When policies + conditions -> mode".** A pipeline is a scope and an ordered list of rules; every rule of every pipeline in scope is evaluated, administrators' pipelines in console order and then the user's own, and there is no first match and no "everything else". A rule names one or more **policies** (what it looks for and hides), optional **conditions** with `match` all or any (each negatable; `finds` counts the distinct items of the rule's own policies combined and names no policy), and a **mode**: `off` < `detect_only` < `anonymise_restore` < `anonymise` < `redact` < `block`, with optional per-entity-type overrides. **Block first** (`routing_refused`, unchanged for Cerea; a content rule that blocks, or records under a condition, may have no policy); otherwise the first rule to hide a span decides how, from one detection pass over the original text. `detect_only` records in the log and replaces `observe_only`. Kinds are **`extract`** (was `read`; actions default extractor < extract with < block) and **`content`** (chat, embeddings and rerank), and a content pipeline's target has an optional **model type** filter (chat, embedding, rerank). **Policies keep only what to look for** (items, engine, thresholds, allow-list, placeholder style): no mode, no default mode; user policies lose per-entry modes the same way, and the console's policy editor has no mode selectors. API: `rules[{policies, match, conditions, mode, overrides, action?}]`, `target.model_types`; `otherwise`, `observe_only`, `redact_with` and a policy's `mode` are refused with a 400; the Test result lists every rule and `claims` (which rule claimed which span) instead of `ladder` and `policy_types`; `routing.kind` in new log rows is `extract`, `embed` or `chat`. **Migration `0086` is irreversible (take a backup)**: it merges `chat` and `embed` pipelines into `content`, converts every rule, strips modes from policies after converting them and drops the `otherwise` column; every lossy case is logged (`privacy rules v2 0086`) and listed in ADR 0114 (first-match shadowing is gone; a refusal with no policy migrates as an enabled no-policy block; mixed or negated `finds` conditions and an "everything else" that cannot be said as "none of the rules above" are kept switched off with a note; items that were `off` are dropped; a policy default mode is written out over every format and entity type the service knows; the first matching rule that hides a span, the first administrator pipeline by position, now decides, which can be less strict than the old strictest-mode fold). Rotating `GATEWAY_REDACTION__PLACEHOLDER_KEY` invalidates embeddings indexed with old placeholders: knowledge bases must be re-embedded. See docs/privacy-routing.md.

## v0.32.1 — 2026-11-10

Paired with Cerea 0.48.0.

- **Detectors: a switch never shows On for a detector that cannot run.** On Admin, Privacy, Detectors, the spaCy and GLiNER cards showed On beside "Not installed". A detector that is not installed, or whose service did not answer, now shows Off and disabled, described by the badge and install hint (or the unreachable message); the stored preference is untouched and shows again once the engine is installed. Console only: the gateway already refuses a request whose policy needs an engine the service lacks.
- **Saving an existing privacy pipeline works again.** The console sent the pipeline's `kind` on update, which the gateway refused ("kind: Extra inputs are not permitted"). The editor now sends `kind` only on create, and the gateway accepts a `kind` equal to the stored one (ignored) and answers 400 `pipeline_kind_immutable` ("A pipeline's kind cannot be changed; create a new pipeline.") for a different one, for administrator and user pipelines alike.

## v0.32.0 — 2026-11-09

Paired with Cerea 0.47.0.

- **Redaction timeout fix.** `GATEWAY_REDACTION__TIMEOUT_SECONDS` now defaults to **30** (was 5): NER screening of a large tool result, such as an Overleaf LaTeX file, took longer and the request was refused with a log line that read `detection service unavailable ()`. The refusal now says what happened: the log gives `screening timed out after 30 s (N characters, M items, engine X)` (never the text), the 502 says the service timed out, and the refused request's row carries a stable `error_code`, `redaction_timeout` or `redaction_unreachable`. The 502's wire error code changes accordingly: it was `redaction_unavailable`, it is now one of those two (Cerea does not read it). The request log API gains `error_code` (the code only, never the message) and the console shows the reason under the status. Fail-open is unchanged apart from the log message. See docs/redaction.md.
- **The extractor's engines are OCR models.** The built-in extractor's engines are now separate models in the catalogue, under the built-in provider: `markitdown` (the plain reader: no OCR), `markitdown-ocr` (markitdown plus RapidOCR) and `docling`, so a client that lists OCR models (Cerea) sees what the deployment can read with. The extractor reports the engines it can run in `/healthz` (`extractor_engines`); a model is offered (in `/v1/models?include=ocr` and the privacy reader pickers) only when its engine is reported, a call to one that is not is refused with `extractor_engine_unavailable`, and a rule naming one is refused as a read that cannot be done. The extractor treats an explicit `X-Extractor-Engine: markitdown` as OCR off even on the OCR and Docling images. **Privacy pipelines**: "read with" picks among these models and any remote OCR model; the separate Engine choice is removed (the `engine` field of a rule's action, the `engines` list of the options, `engine` and `engine_by` of the Test result, and the console's Engine select), as is the `builtin` reader. **Migration `0085`** creates `markitdown-ocr` and `docling` (copying `markitdown`'s active and public flags and its grants; unpriced) and rewrites stored rules: `builtin` with engine `markitdown`, `ocr`, `docling` reads with `markitdown`, `markitdown-ocr`, `docling`; `builtin` with no engine reads with `markitdown`; every change is logged (`extractor engine models 0085`). A rule is only pointed at a model on the extractor provider: if a model of that name exists elsewhere (a remote service, an alias) the rule reads with `markitdown` and the log says so loudly; a missing `markitdown` row is recreated (0041's defaults) and logged. The built-in readers (every model on the extractor provider, and the provider) can no longer be deleted: 409 from the API, Delete disabled in the console; deactivating and grants still work. See docs/extractor-engines.md and docs/privacy-routing.md. **Upgrading a stack with a locally built extractor** (the OCR or Docling image is not published): rebuild it for this release from the kit folder, `./dev/build.sh --ocr` (or `--docling`), then `docker compose up -d --wait extractor gateway`; until then the old image reports no engines and only `markitdown` is offered.
- **Detectors tab and a privacy master switch.** The Redaction service tab is now **Detectors** (`/admin/privacy/detectors`; the old route redirects): one card per detector the redaction service reports, the patterns, spaCy and GLiNER, each with an On/Off switch, its capabilities and "used by N policies". Switching off a detector an active policy uses is refused with a 409 naming the policies, and a policy can only choose detectors that are on (the editor's engine picker, formats and entities follow). Per-engine switches are stored on the append-only engine rows (**migration `0084`**: `spacy_enabled`, `gliner_enabled`; null means the older `presidio_ner` applies, so existing rows behave as before). The engine list is gone from the console: **Privacy: On / Off** at the top of the Pipelines tab is the old `noop` engine under a clear name (inline confirmation to turn it off, a warning banner across the Privacy area while it is off). `GET /api/admin/privacy/engines` reports `enabled` and `used_by` per engine and `patterns_enabled` and `patterns_used_by`. **The switches are enforced on the request path**: an ask that needs a switched-off engine or detector family is refused with a 503 naming the policy (never fail-open, whatever `fail_open` says), save and activation check a policy against what is on now (including a policy that names no engine, which reads with the service's default), the in-use refusal also counts users' own policies and uses the service's real default engine, every engine or master-switch change is audited with a reason (a default one when none is given), and turning privacy on restores the engine that was running. **Migration `0084`** also switches off any AGE, ID or EMAIL format a policy still acted on (kept under formats, with a log line): nothing ever detected them. The fold of confidence thresholds, including a user's own tightening, no longer lets another policy's higher threshold loosen an entry that left the default. Also: the Capabilities cards on the settings page are two lines at every width.
- **Two redaction fixes.** A type's confidence threshold is now the lowest any acting entry sets (entities, formats, custom entities), so a stricter pattern or keyword list of the same name no longer puts the type back on the deployment default. A user's own pattern may not take the name of an administrator's pattern, keyword list or custom entity (as it already could not take a format or entity name); the name is refused rather than the fold changed.
- **Redaction policy editor fixes.** (1) Every row of the editor, built-in formats, entities, keyword lists and custom entities as well as custom patterns, now carries the **placeholder style** select (tagged or same length); it appears when the action writes a token (the two Anonymise actions; redact writes the bare label and block refuses). (2) **AGE, ID and EMAIL are no longer advertised as pattern formats.** They came from Presidio's spaCy recogniser, whose label map lists them although the stock models never emit them; the redaction service now partitions `pattern_entities` and `model_entities` by the recognisers actually loaded (a deterministic recogniser is a pattern, a model-backed one is NER, an unloaded one advertises nothing). Policies that listed them under formats never matched anything (nothing could produce them); such a policy is kept: the console moves it to the entities when the engine finds it, otherwise keeps it **turned off with a warning**, and the API accepts an unlisted format only while it is `off`. (3) **Entities need an NER engine.** When the redaction service has none, the console hides the Entities section and says "No NER engine is installed in the redaction service; entities need one." with a link to the docs; the engine picker offers only available engines, custom entities only appear with GLiNER; the API refuses an entity item with the same message, and My privacy offers no model-backed types and refuses them (`GET /api/me/privacy/options` gains `ner_available` and `ner_note`). **New policy from template** (administrators, and users for their own policies): six built-in examples (secrets and credentials, personal and banking data, government IDs, contact details, network and infrastructure, health identifiers), offered and never seeded, that add only what the service reports and name what they skipped. See docs/redaction.md.
- **A user's own pattern no longer breaks the test box.** A custom pattern in a user's policy was also listed as an entity type, so it was asked of the redaction service (a warning on every request, and a 503 from `POST /api/me/privacy/test`). Patterns and keyword lists are evaluated in the gateway and are never asked of the service. **Compose default:** `GATEWAY_OIDC__ACCEPTED_CLIENTS` now defaults the machine client to `opencode-enrollment`, like `GATEWAY_OIDC__MACHINE_CLIENT_ID`; with `OIDC_MACHINE_CLIENT_ID` **unset or empty** (the `:-` default covers both), device-flow tokens from that client are accepted instead of refused with 401; to turn the machine client off, set `OIDC_ACCEPTED_CLIENTS` explicitly. A user's pattern can no longer be named like an entity type (`PERSON`, `EMAIL_ADDRESS`, a type an administrator's policy uses): labels and types share one name space, and such a pattern would have stood in for the type. A pattern or keyword list never removes a type from what the detection service is asked for.
- **Privacy: policies and pipelines (ADR 0113, phases 0 and 1, revised).** Redaction and routing become two objects, one job each. A **redaction policy** is *what to find, and hide* (items in two groups, patterns and entities, a mode for each, and a NER engine) and has **no scope**. A **pipeline** is *when and how*: a kind (read: `/v1/ocr`; embed: `/v1/embeddings` and `/v1/rerank`; chat: every chat surface), a scope (who: all, users, groups or keys; target: all, only or all except, over providers and models), ordered rules (conditions → action, the **first match wins inside the pipeline**, observe-only rules are logged and the search goes on) and a fixed last rule, "everything else". **Every pipeline in scope runs and the results combine**: where a request is handled is a **ladder** and the highest level wins (read: default reader < read with a chosen reader < refuse; embed and chat: pass < refuse); the policies each pipeline chose **add up** and the strictest mode wins per entity type (the fold of ADR 0038, unchanged); an administrator pipeline's reader and engine hold over a user's; the 403 and the log name the rule that set the winning level (the administrator's on a tie); the trace lists every pipeline in scope. Reading: *read with* names any configured `/v1/ocr` model (the built-in extractor with an optional engine, or another OCR provider such as a facility reader), overrides the model the caller named, fails closed for a link document read by the built-in extractor or a reader the caller is not granted, and after a reroute the pipelines that guard the new reader also run (bounded). Conditions: file type, "is a scan" and file-name globs (read), "**\<policy\> finds at least N items**" (read, embed, chat) and "classified as \<classifier\>"; a file-name-only protection warns that a rename defeats it. Any non-refuse action may add one **redact with** policy: on the returned text (read), the input (embed) or messages and tool results (chat). **Whole files leave whole**: a file sent to a remote reader is not redacted before it goes, only the text that returns. **There is no "local"**: `providers.is_local`, its checks and the embed `local` action are gone, and there is no reroute between models for embed or chat. **User pipelines**: a user writes pipelines for themselves only (their who is fixed, enforced by the server) whose actions can only tighten (read with a reader they are granted, refuse, redact with an administrator's policy or their own, an engine); their own policies use custom patterns and the entity types an administrator makes available, and they may name only the administrators' policies marked shared with users; the combination is monotone, so a user's pipeline can never loosen anything. `/api/admin/privacy/{pipelines,policies,classifiers,engines,settings,options,test,status}` (audited) and `/api/me/privacy/{pipelines,policies,options,in-force,test}`; new `GET /v1/pystino/privacy` lists, for the calling user and per embedding and chat model, what the pipelines in scope do in short words ("refuses text where Codenames finds an item", "redacts with Default"), for a client to show beside the embedder choice. The old `/api/admin/redaction/rules`, `/api/me/redaction/{rules,in-force,test}` and `/api/admin/privacy/rules` are replaced. Works with any client: no Cerea headers; every embedding or chat input is judged separately and in full; text too large to check, a file of unknown name or type, an unavailable detector, and a read that cannot be done all fail closed; a worker that never loaded the pipelines answers 503. **Console**: Admin, Privacy has five tabs, **Pipelines**, **Redaction policies**, **Classifiers**, **Redaction service** and **Test** (the real combination with every pipeline in scope and its trace, the reroute hops, the ladder winner, who chose the reader and engine, and the policy table with the strictest mode and its source), with one "How it works" overlay and the explanations in tooltips; users get **Privacy pipelines** (their own pipelines and policies, the administrator's read-only, a test box locked to them). `/admin/redaction`, `/admin/privacy/hidden` and the old rule links redirect (a redaction rule kept its id as a policy). **Migration `0082`**: every scoped redaction rule becomes a policy (same id) plus an administrator pipeline per kind with the rule's scope, a user's own rules (ADR 0112) become a user policy and three user pipelines, routing rules from the first build become rules in per-kind pipelines (a `local` action becomes `refuse`), and `providers.is_local` is dropped; a contract test proves byte-identical redaction on chat, responses, embeddings, rerank and both readers for representative configurations, and that a deployment with no rules behaves exactly as before. A condition that cannot be decided (detector down, input too large) matches only on a protective rule with a non-negated condition; otherwise the request is refused with a 503 (`privacy_undecidable`). A user's pipeline is folded after every administrator's and can never decide the allow-list or replace the environment's policy.  Reroute hops are fail-closed (the pipeline guarding the current reader decides the next hop; running out of hops refuses). Deactivating a policy a pipeline applies is refused. The migration's downgrade writes policies back as scoped rules (or refuses unless `PYSTINO_ALLOW_LOSSY_DOWNGRADE=1`). See docs/privacy.md, docs/privacy-routing.md and docs/redaction.md.
- **Privacy: one detection vocabulary (ADR 0113, section 0c).** Redaction policies are the **only** object that finds things, and a pipeline condition counts what a policy finds. A policy's items come in two groups that are never mixed, in the API and in the one editor: **Patterns** (fast, deterministic: the redaction service's built-in formats, regular expressions evaluated in the gateway under RE2, and new **keyword lists**: a name, comma-separated words and phrases, whole-word match, a *case sensitive* checkbox, accents folded unless case sensitive, evaluated in linear time with no regular expression built from the list) and **Entities** (NER, probabilistic: the types the policy's **engine** exposes, each with a mode and a threshold, and custom GLiNER types, an UPPER_SNAKE name plus a natural-language label). A policy chooses its **NER engine**, spaCy or GLiNER, among those the redaction service reports available (none: the deployment default); a request whose policy needs an engine the service no longer has is refused with a 503 naming the policy (`redaction_engine_unavailable`), and when policies of different engines combine the service is called once per engine and the spans merged with the strictest mode. New mode **`detect only`** (found and counted, never hidden; just above `off`; the strictest-mode fold and the tighten-only user rules are unchanged). New condition "**\<policy\> finds at least N items**" (is or is not; read after a local read, embed, chat) counts distinct items in any mode but `off`; the Test trace lists each item with its group and, for entities, engine and score. The patterns part never fails; if the NER part cannot run the existing fail-closed rule applies (a protective rule acts, otherwise a 503 naming the rule), `fail_open` notwithstanding. "**Classified as \<classifier\>**": a classifier is a decision model, a chat model plus a topic in plain words, shipped as scaffolding (no model bundled, none seeded; classifying sends the text to that model's provider, which the console says). **Reading decides from the file**: `finds` and `classified` are for embed and chat only; the API refuses them on a reading rule with a 400, and the scan probe reads a file only to tell whether it is a scan. A fold takes the strictest mode over every table that names a type, in every policy (a `detect only` entity never lowers another policy's keyword list). A condition is undecided, not "found nothing", when the engine cannot serve a requested type, and an undecided rule stands in for a match only if no later enabled rule of its pipeline is stricter. Wire limits are aligned (a custom label 80 characters, 30 custom types per policy and per engine across active policies; a named 503, never a 500). The migration's downgrade writes the rows back. The redaction service bounds its GLiNER queue (503 `engine_busy`) and no longer asks the model for pattern type names. **Removed**: the hidden quick check and the health, IDs and language conditions, the "detector profiles" and their "take effect later" refusal. Nothing in Pystino is specific to any topic. A **Try it** box in the policy editor runs the real detection with no side effects (`POST /api/admin/privacy/policies/try`). New `GET /api/admin/privacy/engines`, `/api/admin/privacy/classifiers`, and `shared_with_users` on policies (users may name an administrator's policy, to apply or to count, only if it is shared). The redaction service gains `ner_engines` in `/healthz`, `ner_engine` and `custom_labels` on `/detect`, 409 `engine_unavailable`, and `score` and `engine` on spans (built on its own branch). **Migration `0083`** (only unreleased #52 data exists): policies are rewritten in the two-group shape with the engine null (byte-identical redaction, the contract test, extended for keyword lists and the engine field); a condition on IDs becomes "finds at least 1 item" of a policy "Identifiers (migrated)" listing the formats the quick check knew as `detect only`; a rule that used health or language has **no equivalent** and is **kept, switched off, with the condition removed and a note** shown as a warning (a protective rule can then only apply to more requests when turned on; a rule that only passed requests is also made observe-only), and every conversion is named in the migration log; policies users already apply are marked shared so nothing stops working; `detector_profiles` and the `profile_id` columns are dropped. See docs/privacy-routing.md and docs/redaction.md.
- **What Pystino saw and what handled it, on every request.** The redaction log entry and the opt-in `pystino_redaction` summary gain a `routing` object: kind (read, embed, chat), the file type and whether it is a scan (the file name only in the per-response summary, never in the log), the target, the number of items each counted policy found (and what each classifier said) when a pipeline asked, and what handled it (extractor, fallback reason, reader and engine, the rule that set the winning level with its pipeline, the policies applied) plus every pipeline that was in scope and the rule that fired in each. Once a pipeline does routing, every request is logged, including those where nothing was hidden; a deployment with only redaction policies logs as it always did. `/v1/ocr` and `/v1/embeddings` now return the summary too when asked. The user's Redactions page shows it. Compatible: clients that ignore unknown fields need no change, and without pipelines and without the header nothing changes.
- **Console sign-in returns to the console.** A console page opened without a session (for example from a link in a phone app) signed in and then landed on the origin root, which on a kit is the chat app. It now returns to the console page that was opened, and to `/console` when there is nothing better; a `next` of `/` is no longer honoured.
- **Extractor engines: Docling, and OCR for scans.** The local document reader gains `EXTRACTOR_ENGINE=docling` (layout, reading order, tables as Markdown, RapidOCR for scanned pages; Word, PowerPoint and Excel through Docling, with markitdown and antiword as fallbacks) and RapidOCR for scanned pages and pictures on the default engine (`EXTRACTOR_OCR=rapidocr`). Both are image variants built locally (`--build-arg EXTRACTOR=ocr|docling`, tags `-ocr` and `-docling`); the default `-pattern` image is unchanged. Weights are baked in at pinned revisions with SHA-256 checks, nothing is downloaded at runtime, and threads, pages and time per document are bounded (`EXTRACTOR_THREADS`, `EXTRACTOR_MAX_PAGES`, `EXTRACTOR_TIMEOUT_SECONDS`). An `X-Extractor-Engine` request header picks the engine for one request. The API and response shape are unchanged. The Docling table-structure weights are under CDLA-Permissive-2.0 (permissive, redistributable, not OSI-approved; accepted by the owner), so the image carries a `NOTICE.md`, the agreement text and licence labels, and may be published later; for now it is built locally. See docs/extractor-engines.md for licences and measurements.

## v0.31.0 — 2026-11-08

Paired with Cerea 0.46.0.

- **Redaction visibility for users.** Users get a **Redactions** page next to Your usage: the administrators' rules in plain words (read-only), a log of requests where something was hidden or refused (what kind of value, how many, which rule decided; never the values), their own rules and a box to try text against all of them. A user's own rules fold in after the administrators' and can only tighten: a custom pattern (same RE2 engine and limits as an administrator's) and a stricter mode per entity type; no `off`, thresholds or exceptions, and a rule that is not stricter than the administrators' is saved and inert. `/api/me/redaction/{rules,in-force,test,events}`, and `GET /api/admin/redaction/events` for administrators (own-key requests left out). Migration `0080` adds `user_redaction_rules` and `usage_records.redaction_detail` (the log entry, on the usage row, so no extra write; retention is the request log's).
- **Per-response redaction summary.** A request with `x-pystino-redaction-summary: 1` gets a top-level `pystino_redaction` object on `/v1/chat/completions` (in the body, or on the final stream chunk): whether redaction applied, per type the count, mode, deciding rule and where the value was. Absent when redaction is off; without the header responses are unchanged. With `x-pystino-redaction-values: 1` and the user's own sign-in token (an external IdP token or the bundled IdP's session token; never a standing API key) it also carries the substituted originals, in that response only and never stored. Not sent: a cost (settled after the response).

## v0.30.0 — 2026-11-08

Paired with Cerea 0.45.0.

- **Redaction image: medium spaCy models.** `SPACY_MODELS` now accepts `en_core_web_md` and `it_core_news_md` (3.8.0, pinned), about 40 MB each and roughly twice as fast as the `lg` models, somewhat less accurate on names; suited to small boxes. Also fixes an Italian-only NER image (for example `SPACY_MODELS="it_core_news_md"`) failing at startup with "supported languages have to be consistent".
- **A provider without a model list tests as reachable.** Servers such as text-embeddings-inference answer `/models` with 404 but serve embeddings; the connection test now checks `/health` and `/info` beside the version path and says "reachable, add its models by hand" instead of "not reachable". A base URL missing `/v1` still gets the hint.
- **Security: `/docs` and `/openapi.json` are closed by default.** Unauthenticated callers no longer get the API schema. `GATEWAY_DOCS_ENABLED=true` serves them again, for development; `scripts/export_openapi.py` and the console's generated types are unaffected.
- **Security: bring-your-own-key provider replies are bounded.** A private provider's reply is cut off at 64 MiB (`GATEWAY_UPSTREAM__BYOK_MAX_RESPONSE_BYTES`) and the gateway waits at most 300 s between reads (`GATEWAY_UPSTREAM__BYOK_READ_TIMEOUT_SECONDS`), so one member's host cannot hold a worker.
- **Security: callers cannot set a router's routing fields.** `models`, `provider` and `route` in a request body are dropped before it goes to a router-type provider such as OpenRouter.
- **Docs: two known limits written down.** Redaction does not cover tool definitions, `response_format` schemas, `metadata`, `user` or image URLs; an abandoned stream is billed from an estimate that omits reasoning the provider never streamed.
- **Valkey down at startup no longer means silent per-process counters.** With `GATEWAY_VALKEY_URL` set and Valkey unreachable at boot, the gateway logs `COUNTER STORE DOWN`, `/readyz` reports `degraded`, and quotas are answered from the ledger (or refused, per `GATEWAY_QUOTA__FALLBACK_TO_DATABASE` and `FAIL_OPEN`) until a restart with Valkey up. An empty `GATEWAY_VALKEY_URL` still means single-process.
- **Security: usage exports neutralise spreadsheet formulas.** In the usage report and request log CSVs every text cell (names, labels, tags, models) that starts with `=`, `+`, `-`, `@`, a tab or a carriage return is written as text; numbers stay numbers.
- **Security: an abandoned stream is estimated from everything the caller sent and received.** The estimate behind a stream the client dropped before the usage frame now counts image parts, tool definitions and streamed reasoning. Estimates are still billed from our price table, as before.
- **Security: oversized request bodies are refused before parsing.** `/v1` bodies over 64 MB and `/api`, `/auth` and `/scim` bodies over 4 MB get a 413 before authentication or parsing (`GATEWAY_REQUEST_LIMITS__MAX_V1_BODY_BYTES`, `GATEWAY_REQUEST_LIMITS__MAX_API_BODY_BYTES`).
- **Security: `no-store` and HSTS headers.** `/api`, `/auth`, `/scim` and `/v1/me` responses carry `Cache-Control: no-store` unless the route sets its own, and responses over HTTPS carry `Strict-Transport-Security`.
- **An over-long or malformed `x-request-id` is replaced, not a 500.** A caller's id longer than 64 characters or with non-printable characters is swapped for a generated one.
- **Docs: current screenshots.** The README screenshot (light and dark) and the docs pages for providers, models, usage, the request log and quotas show the current console, taken on a test deployment with fictional users and illustrative figures.

## v0.29.2 — 2026-11-07

Paired with Cerea 0.44.0.

- **Console tables stack on a phone.** Providers, quotas, quota usage, users and the audit log draw each row as a labelled card under 640 px instead of clipping the action column, the usage bar or the dates.
- **Developer detail is folded away.** The console build hash, `.env` and `./configure` notes and the search backend's endpoint (with its ADR number) moved into collapsed **About this server** and **How it works** disclosures on Overview, Settings and Search; the card descriptions read in plain words.
- **More developer detail folded away.** "Join mode set in .env" and "Required groups set in .env" on the Identity page, and the `POST /v1/search` endpoint named under the search policy, moved into the folded **About this server** and **How it works** sections.

## v0.29.1 — 2026-11-06

Paired with Cerea 0.44.0.

- **The same upstream id at two providers imports.** A model is identified upstream by (provider, upstream id), but the import's "already in the catalogue" check was deployment-wide, so importing `clef-flash`, `qwen3-embedding-8b` or `whisper-large-v3` from Melious was refused when Cortecs already had it, even with a prefix. The check is now per provider (this provider already has that id); the name check stays global. Discovery, drift ("no longer offered"), prices and routing already key on the provider or the model row, and no database constraint spans providers, so no migration.

## v0.29.0 — 2026-11-06

Paired with Cerea 0.43.0.

- **Reranking models as a model kind.** A new kind **rerank** and `POST /v1/rerank` in the Cohere and Jina shape (`query`, `documents` as strings or `{"text"}`, `top_n`, `return_documents`; `results` with `index` and `relevance_score`, best first; `usage`). Metered per input token like an embedding, priced at the input rate, redacted (query and documents) and routed, granted and quota'd like every other kind; `GET /v1/models` reports `kind: "rerank"`. Provider differences are normalised: documents always go upstream as strings (Cortecs refuses objects), `return_documents` is applied by the gateway, and usage is read from Cortecs's `usage` or Melious's `meta.billed_units`. Limits: `GATEWAY_RERANK__MAX_DOCUMENTS` (1000) and `GATEWAY_RERANK__MAX_TOTAL_BYTES` (2 MiB), 400 beyond. Discovery maps Cortecs's `Rerank` models and Melious's reranker (`qwen3-reranker-4b`) to the kind; the console model pages offer it. No migration. Details: [Reranking](https://paoloviviani.github.io/Pystino/gateway/#reranking-v1rerank).

- **Decision dialects, translated both ways.** A decision provider declares the dialects it speaks natively, each with its path, as data (`DecisionSupport.paths`: Cortecs `decisions` and `systemone`, Melious `systemone` only), and the gateway translates between them as it does between chat completions and Messages (`gateway.translate.decisions`). `/v1/decisions` (the `input` form) and `/v1/systemone` (the `state` form) now work against **any** decision model: the request and the answer are translated when the provider speaks the other dialect and forwarded untouched when it speaks the caller's. predicate is noul, a choice's `choices` are `criteria` keys, a score's `levels` an ordered `criteria` array; `preference` and any question type without a counterpart are a 400 naming them. **Behaviour change:** an `input`-form request carrying `preference` to a Melious model is a 400 (it used to be dropped). Nothing else changes for Cortecs, which still gets both forms as sent. `GET /v1/models` lists `decision_forms` (both) on each decision model. The Melious plugin's own translation moved into the shared module.
- **Melious as a provider.** A built-in catalogue entry (`https://api.melious.ai/v1`, region EU, no training, no content logging) and a small `melious` plugin on the OpenAI-compatible protocol. Discovery reads kinds, limits and EUR prices from its `/v1/models?include_meta=true` (image and speech-to-text models are priced per image and per minute; the reranker is kind rerank). Its decision models (`clef`, `clef-flash`) exist only on System One, so `/v1/decisions` with the `input` form is translated to `/v1/systemone` and the answer back (predicate, choice and score), and a client written for the Cortecs shape works unchanged. `scripts/check_melious_live.py` re-checks each kind against a real key.

## v0.28.0 — 2026-11-06

Paired with Cerea 0.42.2.

- **Label requests, read back your own usage by label.** A `/v1` request (chat completions, responses, messages) may carry an `x-pystino-tag` header (printable ASCII, at most 128 characters; an invalid one is ignored); the usage row stores it (migration 0079). `GET /v1/pystino/usage/tags?tag=…` returns the caller's own totals per tag, optionally between `since` and `until`. Only the caller's own requests are ever read; bring-your-own-key and in-flight requests are left out. Cerea's coding agent uses it to show a session's and a turn's cost as metered by the gateway.

## v0.27.0 — 2026-11-05

Paired with Cerea 0.41.0.

- **Model discovery always reads the provider's whole catalogue.** The console's "Catalogue tag" box is gone, and so are `GET /api/admin/models/tags`, `GET /api/me/models/tags` and the `tag` parameter of `models/discover` and `models/import`. A provider whose plugin names an "everything" spelling (Cortecs: `tag=all`) is fetched with it, so the listing covers every category and models served here under another Cortecs tag (decision, audio, image, embedding, OCR) are no longer reported as "no longer offered upstream".

## v0.26.0 — 2026-11-05

Paired with Cerea 0.40.1.

- **Group capability: console access.** A new `console` capability, per group (console **Groups** and **Settings**, `ACCESS_CONSOLE`), lets you give users the chat and nothing else: without it a user's console visit is redirected to the chat and `/api/me/*` answers 403 `console_not_allowed`, while their `/v1` access is untouched. **On for every existing group and by default for new ones** (migration 0078), so nothing changes until you turn it off; administrators always have the console. Bring your own key needs it: `capabilities.byok` reads false without it. `/v1/me` and `/api/me` report `capabilities.console`. Opening the console without it redirects to the chat's usage page (`GATEWAY_CHAT__URL`, which the Cerea kit sets to `<PUBLIC_ORIGIN>/chat`); with no chat URL a plain "managed through the chat" page is shown instead. Details: [Identity](https://paoloviviani.github.io/Pystino/identity/#console-access).
- **Decision models: discovery and live check.** Importing from Cortecs with the tag `Decision` lists `clef-flash` and `laya` as kind **Decision**, priced from the catalogue. `scripts/test_decisions_live.py` checks the routes, the reported micro-EUR cost, quota settlement and the refusals against a real Cortecs key. (ADR 0100)

## v0.25.0 — 2026-11-04

Paired with Cerea 0.39.0.

- Console: **Your providers and models** now opens by naming the feature ("Bring your own key").

## v0.24.0 — 2026-11-03

Pairs with Cerea 0.39.0, whose deploy kit pins it (tested with the released Cerea 0.38.1). Images: `ghcr.io/paoloviviani/pystino-gateway:0.24.0`, `ghcr.io/paoloviviani/pystino-redaction:0.24.0-pattern`.

**To update:** with Cerea's kit, update to Cerea 0.39.0 (`cd ~/cerea/kit && git pull && docker compose pull && docker compose up -d`). With Pystino's own `deploy/`: `git pull && docker compose pull && docker compose up -d`. A database migration (0077) runs on start.

### Security

- **Redaction could let a re-sent text through unredacted after a policy change.** The detection cache did not tell "nothing enabled" apart from "everything", so a text first seen while no redaction rule applied stayed cached as clean after an administrator added a catch-all rule, and conversation history re-sent on later turns went upstream unredacted until the gateway restarted. Fixed; present since 0.1.0. If you rely on redaction, update. (#30)
- **CVE-2026-98432 (Linux kernel, critical):** the bundled Caddy proxy in `deploy/` no longer accepts Multipath TCP, the public exploit's path. This only narrows the exposure: patch the host kernel (Ubuntu 24.04: `linux` 6.8.0-149 or later), and until then drop IPv4 TCP packets carrying IP options on the host (rule in Cerea's `kit/CHANGELOG.md`, 0.39.0). (#29)

### Bring your own key

- **Users in a group with the new `byok` capability can add their own providers (with their own API key) and models**, and use them privately as `my/<name>` on every `/v1` surface. Nobody else sees or uses them. Off by default: an administrator turns it on per group (console **Groups**), or sets the default for new groups (**Settings**, or `ACCESS_BYOK`). (#25)
- **Usage on your own key is shown, not charged:** it is recorded for the user's information (in its own currency, never summed with the deployment's), never counted against quotas or billed to a group, and kept out of reports, CSVs and the request log. (#25)
- **Network guard:** a private provider may only reach public addresses, checked at connect time (no DNS rebinding window). The administrator switch `byok_private_networks` allows private networks; even then, loopback, link-local/metadata addresses, the stack's own service names and the gateway's own subnets stay refused. (#25, #26)
- **Console:** users get **Your providers and models** (the same screens administrators use) and see own-key usage apart; administrators get the capability on Groups and Settings, and a **Private providers** page to see every user's providers and models (never their keys) and disable or re-enable them, audit-logged. (#27)
- Details: [Bring your own key](https://paoloviviani.github.io/Pystino/byok/).

### For maintainers

- `scripts/test_byok_live.py`: a live check of BYOK end to end against a running stack. (#28)

## v0.23.0 — 2026-11-02

Paired with Cerea 0.37.2.

- **Anthropic providers serve chat completions.** Requests to `/v1/chat/completions` for an Anthropic provider are translated to Anthropic's native Messages API, with prompt caching, thinking, model discovery and a built-in price table (including one-hour cache writes). A defaulted `max_tokens` is capped at 32k. (#23)
- **Prices:** Haiku 5.5 is priced at its higher tier.
- **Console:** one Provider selector in the provider form, which now reads each plugin's protocol from the gateway; icons on the administration cards; quota resets in one place, on Quota usage. (#24)

## v0.22.1 — 2026-11-01

Paired with Cerea 0.35.1.

- A free image model shows €0.00 per image in pricing, not a dash. (#22)

## v0.22.0 — 2026-11-01

Paired with Cerea 0.35.1.

- **Image models import priced.** Cortecs image models are imported with a price per image and a per-extra-megapixel rate; billing uses the measured image size, and the basis used is recorded on the usage row. Reports flag image prices.

## v0.21.0 — 2026-10-31

Paired with Cerea 0.34.2.

- **Transcription is a model kind.** `/v1/audio/transcriptions` (and translations) are served, metered per minute of audio and routed like other kinds. Uploads are counted and parsing is bounded. Live-checked against Cortecs, whose transcription behaviour is documented.

## v0.20.0 — 2026-10-30

Paired with Cerea 0.32.6.

- **Redaction placeholders are restored everywhere.** They are put back in reasoning, in tool-call arguments (including streamed ones) and in every copy of the answer. The Responses `instructions` field is redacted too.
- **Echoed fields are screened on the way back in:** what a follow-up request repeats from an earlier answer is checked again.
- **The model is told what a placeholder is** when a request was rewritten, in a system note that follows the policy and stays cache-stable. An entity can use same-length placeholders.

## v0.19.0 — 2026-10-28

Paired with Cerea 0.32.2.

- **Reset one user's consumption of a per-user quota,** and a **Quota usage** page in the console per user. (migration 0074)
- **Images in tool results:** a new `tool_images` model feature, on by default for image-input models and switchable per model in the console.

## v0.18.1 — 2026-10-26

Paired with Cerea 0.28.0.

- **Fix:** document extraction gets its own timeout (`GATEWAY_EXTRACTOR__TIMEOUT_SECONDS`, default 180 s), so a large document may take minutes to read instead of failing at 10 seconds.
- Console: one shell width on every page, so the sidebar never moves; usage, summary and overview pages use the wide layout.

## v0.18.0 — 2026-10-26

Paired with Cerea 0.27.0.

- **A price per request for web-search backends.** Searches through a backend of the gateway's own (`POST /v1/search`, `POST /v1/search/{backend}`) were recorded at a cost of 0. An administrator now sets a price per request per backend on the Web search screen (optional per-tier override, in any currency the ECB publishes a rate for). The price is effective-dated like a model price, so a change never rewrites what an earlier search was billed. A price of 0 means "billed out of band"; a backend with no price is "unpriced". Upgrading bills nothing until a price is set, and earlier searches are not repriced. Reports show unpriced searches, and the usage CSV gains a trailing `unpriced_own_searches` column. Cost quotas count search cost. (migration 0072, additive; new endpoints `GET` and `POST /api/admin/search-prices`)
- **Console:** the redaction rule page reads top-down with a live summary and a test box, and previews an unsaved policy; the read-only provider catalogue list is gone from the Providers page (the catalogue itself stays).

## v0.17.2 — 2026-10-24

Paired with Cerea 0.23.1.

- **Security:** the console build stage uses Node 24.22.1 (Brotli decoder fix, CVE-2026-111497).
- Console: long values (redirect URIs, ids, tokens) wrap on phones; Presidio-only redaction settings look inactive when Presidio is not the engine in force.

## v0.17.1 — 2026-10-23

Paired with Cerea 0.23.0.

- **Provider facts are stated from dated primary sources:** built-in providers show region, retention and sources; routers say "Various". The console shows them consistently.
- **Endpoints:** Nebius on Token Factory and Mistral on its EU endpoint; the console flags a provider whose endpoint differs from its catalogue entry.
- Console: one type scale, named by role, on every page.

## v0.17.0 — 2026-10-23

Paired with Cerea 0.22.2.

### Changes

- **Local connectors capability.** A new group capability, `local_connectors`, beside `code_agents`; both are offered only when `GATEWAY_CHAT__ENABLED` is on.
- **Keycloak is an ordinary external OIDC provider.** It is no longer a bundled kind or a sync adapter; a group source fed by the Keycloak mirror moves to none when the adapter is withdrawn.
- `pystino idp check` accepts GitLab's device grant.
- Console: wider list pages, row actions behind one overflow menu, denser tables.

## v0.16.0 — 2026-10-22

Paired with Cerea 0.22.1.

- **Decision models:** `/v1/decisions` and `/v1/systemone` are served as a metered model kind, routed like OCR. (ADR 0100)
- **Fix:** workers starting together no longer race on the bundled-directory startup migration.
- Console: capability defaults are a "New groups" select with two matching bulk buttons.

## v0.15.0 — 2026-10-22

Paired with Cerea 0.21.1.

- **Provider catalogue in YAML,** with an operator override directory.
- **Reports by serving provider,** a daily report split by a second key, and usage charts in the console (amounts to the cent).

## v0.14.0 — 2026-10-22

Paired with Cerea 0.21.0.

- **Routing policies:** several targets per alias, a selection rule (the cheapest rule weighs input against output prices), stickiness and fallback. An upstream 401, 402 or account-shaped 403 falls back to the next target. A route editor in the Routing tab; the request log shows the attempt number.
- **Per-user quotas:** a global quota rule may apply to each user, and a user rule may override the each-user ceiling for that user. Console checkbox and "each user" option.
- Fix: an unknown "unavailable" reason no longer blanks the Routing tab.

## v0.13.0 — 2026-10-21

Paired with Cerea 0.16.2.

- **Admin audit log:** administrators' configuration changes are recorded, with a console page.
- **Request log:** one line per request, never any content, as an API and a console page.
- **Images are priced by size.**
- Fix: quota admission reads the clock after its rule query, not before. The usage report no longer blames a provider for a client disconnect, and deleting a user blanks their stored reply text.
- The opencode install command pins opencode 1.19.3.

## v0.12.0 — 2026-10-20

Paired with Cerea 0.16.1.

- Console: the navigation is a collapsible sidebar, grouped like the administration landing page.

## v0.11.1 — 2026-10-20

Paired with Cerea 0.16.0.

- Docs: one page for the billing-group rule (**Billing groups**), linked from everywhere it applies. Routing appears on the administration landing page.

## v0.11.0 — 2026-10-19

Paired with Cerea 0.15.13.

- **`/v1/models` lists models by the user's billing group,** the same rule admission already used.

## v0.10.0 — 2026-10-19

Paired with Cerea 0.15.11.

- **Model aliases.** An alias resolves to one target model and the request is billed to the target; reports say "via alias", and `/v1/models` shows an alias card with the target's capabilities. The grant endpoints take an alias id. A **Routing** tab in the console manages them. (ADR 0101)

## v0.9.6 — 2026-10-18

Paired with Cerea 0.15.9.

- A price typed by hand at import can be in any convertible currency.

## v0.9.5 — 2026-10-18

Paired with Cerea 0.15.8.

- A generic catalogue's token limits reach the model, priced or not.

## v0.9.4 — 2026-10-18

Paired with Cerea 0.15.7.

- A price typed at import can carry cache rates, and Discover offers cache rates on embedding rows too.

## v0.9.3 — 2026-10-18

Paired with Cerea 0.15.6.

- **The console speaks from a message catalogue,** so it can be translated; the docs say how to add a language and how to find what is not translated.
- **Discover:** a model without a listed price can be imported with a price typed on its row; a manual price must name a listed model.

## v0.9.2 — 2026-10-17

Paired with Cerea 0.15.4.

- A model's display name is settable and shown wherever a name is read.

## v0.9.1 — 2026-10-16

Paired with Cerea 0.15.3.

- Fix: a claimed invitation no longer reads as "Invited".

## v0.9.0 — 2026-10-15

Paired with Cerea 0.13.2.

- **Group quota rules can cap each member** instead of the group's total. (ADR 0098)

## v0.8.2 — 2026-10-15

Paired with Cerea 0.13.2.

- Usage notes in the console collapse to one line.

## v0.8.1 — 2026-10-14

Paired with Cerea 0.12.0.

- Fix: a new default group gets the deployment's capability defaults when it is created.

## v0.8.0 — 2026-10-14

Paired with Cerea 0.12.0.

- **Capabilities are per-group flags,** and a setting supplies the defaults for new groups. (ADR 0096 amendment; migration 0060)

## v0.7.1 — 2026-10-14

Paired with Cerea 0.11.2.

- The gateway refuses to start only for a `code_agents` restriction that can never fire, and warns when the named machine client looks misnamed.

## v0.7.0 — 2026-10-14

Paired with Cerea 0.11.2.

- **Group capabilities:** chat-only users, and per-group `code_agents` and `api_keys` capabilities, with settings, console toggles and a badge. Keys and machine clients are refused when the capability is missing, and `/v1/me` reports both. (ADR 0096)
- A restriction that can never fire makes the gateway refuse to start.

## v0.6.0 — 2026-10-13

Paired with Cerea 0.11.0.

- **IdP groups reach local groups only through a mapping.** One **Map** dialog in the console maps a seen identity-provider name to a group, and the seen list shows every unmapped name. Migration 0058 turns the group claims already feeding groups into mappings, without touching a mapping the operator already made. `pystino idp check` says to map full paths.

## v0.5.0 — 2026-10-13

Paired with Cerea 0.10.17.

- **Join modes** for identity providers, with pre-registration (any provider, claimed by verified email), invitations, an approval queue and an access-group gate. The gate answers on every path, keys included (`/v1` refuses with 403), with per-mode refusal texts. Existing policy is folded into the new modes (migration 0057). Console: join modes, invite dialog, approval queue. (ADR 0095)
- The Authentik outbound-SCIM dialect is supported, and an invite-mail failure fails safe.
- `pystino idp check` fails loudly without the device flow and names the join mode.

## v0.4.2 — 2026-10-12

Paired with Cerea 0.10.12.

- GitLab machine tokens are accepted through Doorkeeper's token info.

## v0.4.1 — 2026-10-10

Paired with Cerea 0.10.1.

- Fix: the Identity page's provisioning hint describes the state the box is in.

## v0.4.0 — 2026-10-08

Paired with Cerea 0.7.2.

- **Opaque OIDC access tokens are accepted** by introspection (GitLab), and every bearer rejection logs its reason.
- **IdP groups are imported by hand by default,** and there is a default group everyone joins.
- Fix: migrations 0032, 0035 and 0040 run on SQLite again.
- Maintainers: docs checked against the code; a Development guide; ruff format enforced in CI.

## v0.3.2 — 2026-10-06

Paired with Cerea 0.4.5.

- Every administrator-supplied reason is optional. The console's text is a step larger, in the Inter font.

## v0.3.1 — 2026-10-06

Paired with Cerea 0.4.4.

- **Fix:** quota rebuilds replace counters with the ledger instead of adding to them, and cold windows are detected from the counters. Quota health and reconcile are in the admin API and console.
- Redaction image is built in CI for the deploy kit's document reader.

## v0.3.0 — 2026-10-06

Paired with Cerea 0.4.0.

- `POST /v1/search` accepts an optional backend the caller is granted.

## v0.2.6 — 2026-10-05

Paired with Cerea 0.3.6.

- Scanned PDF pages can be returned as images on request, page by page, by the local extractor.
- Stored reply text is cleared after a retention window (24 hours by default).
- Legacy Word `.doc` files are read whatever their name, and the extractor's reason reaches the caller.
- A disabled previous identity provider that nobody signed in through can be removed from the console.

## v0.2.5 — 2026-10-04

No operator-facing changes.

## v0.2.4 — 2026-10-04

Paired with Cerea 0.3.3.

- The release manifest's upstream images are pinned by digest, and the console's "How it works" links to the published docs.

## v0.2.3 — 2026-10-04

- The console and the docs landing page link to the opencode setup one-liner.

## v0.2.2 — 2026-10-04

- **opencode setup script:** a public one-liner, served by the gateway, that points opencode at the gateway with an API key; it merges into the global config.

## v0.2.1 — 2026-10-04

- Console: dark faint text reaches a 4.5:1 contrast ratio.

## v0.2.0 — 2026-09-29

First published release of the code: the gateway (accounting, quotas, per-caller model access, redaction), the console and the identity section. Provider Test probes work per plugin, and the local extractor is listed for OCR and cannot be deleted. Docs say who acts on each operator page, and deployment covers serving satellite chats.

## v0.1.0 — 2026-09-29

First tagged version, the same code as v0.2.0 before publication. It includes the identity stack: one environment-owned identity provider, bundled Authelia accounts with a default `users` group, linking by email, admin merge, delete with chat erasure, `pystino break-glass` and `pystino idp check`, and the console Users page.
