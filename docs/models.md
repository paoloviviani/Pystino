# Models

For administrators. The list of models is an allowlist: **a model is invisible until a group is granted it** or it is public. Manage them on **Models**.

![The Models page, grouped by kind, with prices and access.](screenshots/models.webp)

## A model's name and its display name

A model's **name** (`id`) is what requests send, and what grants, prices and chats refer to, so it is set once and cannot be renamed. The **display name** is the label pickers show and can change any time.

Kinds are chat, embedding, rerank, image, transcription, speech, OCR, decision and search. A model serves only its kind's routes.

## Adding models

**Discover from providers** compares a provider's list with what you serve and offers new models, models the provider dropped and models with no price. Tick the ones to import. **Importing grants no access.** Each row shows a **Kind** box, set to what discovery found; you can change it, or set one kind for all selected.

Discovery reads each model's context window and output limit. `max_input_tokens` is yours to set; the catalogue never fills it. If a provider's list is read poorly, a [provider file](add-provider-file.md) can say where its values are or state them.

For a provider of type **Mistral**, discovery reads each model's kind, context window, image and audio input, tools and reasoning from Mistral's list, and fills the reasoning efforts of the models whose levels Mistral publishes (Mistral 5 Nano and Flash, Large 4, Medium 3.5, Small 4, GLM 5.3, 5.3 Flash and 5.4, DeepSeek V4.1 Flash). For other reasoning models, declare the efforts on the model's page. Moderation and classification models are not offered. Mistral's list has no prices, so discovery uses the ones on its price page, recorded in the [catalogue](provider-catalogue.md) with their date, at 1.1 times per token on Mistral's EU and US endpoints, as Mistral bills them. A model with none recorded (such as Medium 3.5) needs *fill missing prices* or a typed price. Voxtral Small always needs a typed one: Mistral also bills its audio per minute, which the gateway does not meter on chat.

**A model the provider lists without a price cannot be imported**, because it would be served free. Type a price on its row: input and output per million tokens (decision and chat need both; embedding and rerank need input), a page rate for OCR, a per-minute rate for transcription, per million characters or an input rate for speech, per image for images (or both input and output per million tokens), optional cache rates. A price in another currency than the gateway's is refused. Search tiers are priced on **Web search**. A price the provider publishes wins over a typed one, and the result says so. The exception is a row whose kind you changed to one that price cannot bill (token rates for a transcription or OCR model, say): it is treated as unpriced, so you type the new kind's rate. For a transcription model that is billed per token, enter the token price on the model's page after import. History records where each price came from (`catalogue`, `community` for a public list, `manual` and others). [Where a price comes from](prices.md#where-a-price-comes-from) gives the order. For a provider you described yourself, its [file](add-provider-file.md) can read or supply the prices.

Self-hosted servers import free ([Self-hosted servers](self-hosted.md)). A model can also be added by hand.

## On a model's page

- **Capabilities:** kind, input and output types, features (**Other features**, including `realtime_transcription`), **Images in tool results**, default and declared reasoning efforts.
- **Price history** and **New price**; past requests keep their rate ([Prices](prices.md)). The form asks only for the rates the model's [kind](prices.md#what-is-billed) is billed by, plus any token rate the current price already charges (not for OCR or search, which never count tokens). A transcription or image model billed per token has those rates under **Priced by token instead**. The history shows the kind's columns, and any other column that holds a rate in an older price.
- **Access:** **Public** (every user can use it, without a grant), groups and users. Each change is saved at once.
- **Refresh price from provider**, **Check the server** (self-hosted), or **Update from the other gateway** (a Pystino provider).
- The aliases that point here, so you see what deleting or deactivating would break.
- An *Out of credit* notice when its provider is [marked](providers.md#a-provider-that-is-out-of-credit).

Deleting a model keeps the spend recorded against it. A model that a [quota](quotas.md#limiting-a-rule-to-one-provider-or-one-model) names cannot be deleted.
