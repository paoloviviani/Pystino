# Add a provider with a file

For administrators. Use **Providers → Provider catalogue** in the console (no restart required), or a file in `providers.d`, when a hosted service or server speaks OpenAI's or Anthropic's API and **Add provider** does not list it. A service with another API cannot be added this way.

The entry gives the provider's name, address and type, and how to get its prices. It holds no key. The [provider catalogue](provider-catalogue.md) page describes every field.

## Steps

1. Either add the entry under **Providers → Provider catalogue** (Form or YAML import, active immediately), or write a `.yaml` / `.yml` file in `providers.d` next to `compose.yaml` (or in `PYSTINO_PROVIDERS_DIR`). File changes reload automatically within 10 seconds, or immediately via **Reload files**.
2. On **Providers**, choose **Add provider** and pick your entry under **From your files** (or click **Add provider with this** from the catalogue row).
4. Paste the API key and choose **Add**.
5. Choose **Test** on the provider's row.
6. On **Models**, choose **Discover from providers** and pick the provider.
7. Check one price against the provider's price page.
8. Tick the models you want and import them. Then give a group access, or make them public ([Models](models.md)).

## The provider's list has prices

The generic type understands only some ways of writing a model list. `model_list` says where to find each value in this provider's list. To see the list, ask for `<base_url>/models` with your key. This example reads Chutes:

```yaml
providers:
  - id: chutes
    name: Chutes
    plugin: generic
    base_url: https://llm.chutes.ai/v1
    model_list:
      currency: USD
      price_per: million_tokens
      fields:
        input_price: pricing.prompt
        output_price: pricing.completion
        cache_read_price: pricing.input_cache_read
        context_window: context_length
        max_output_tokens: max_output_length
```

A path is field names joined by dots: `pricing.prompt` is `prompt` inside `pricing`. Set `price_per` to `token` if the list prices a single token, and check that `currency` is the one the provider charges in. Both are needed for any price. Leave `cache_write_price` out when the list says 0 but the provider's price page does not. A model the list prices at 0 is left unpriced: if it really is free, type 0 when you import it. For a server that charges, use `generic` and not a self-hosted type, which takes no prices here.

## Providers without prices in their API

Some providers' model lists give no prices. Tick **Fill missing prices from public sources** in the Discover window: prices come from LiteLLM's file and [models.dev](https://models.dev), both kept by volunteers ([where a price comes from](prices.md#where-a-price-comes-from)). Each list knows a provider under a name of its own. `models_dev_tag` is the provider's id on models.dev, and `price_file_tag` its name in LiteLLM's file; without them the type's name is used. A `generic` provider needs `models_dev_tag` for models.dev. This example is Groq, whose model list has no prices:

```yaml
providers:
  - id: groq
    name: Groq
    plugin: generic
    base_url: https://api.groq.com/openai/v1
    models_dev_tag: groq
    price_file_tag: groq
    models:
      "openai/gpt-oss-20b":
        features: [tools, reasoning]
        reasoning_efforts: [low, medium, high]
```

For another provider, find its id in `https://models.dev/api.json`.

- **Check a price** against the provider's price page before you import. Where it is wrong, write the right one under `prices`: yours comes before the public lists.
- **A model no list has** stays unpriced. Add it under `prices`, or type its price when you import it. A model is never taken as free.

## A service that is on no price list

If neither the provider nor a public list has prices, write the facts and prices yourself. The name and address here are made up, and the prices are placeholders: replace them with the ones on the provider's price page.

```yaml
providers:
  - id: example-hosted
    name: Example hosted service
    plugin: generic
    base_url: https://api.example.com/v1
    models:
      "example-small":
        kind: chat
        context_window: 262144
        input_modalities: [text, image]
        features: [tools, reasoning]
        reasoning_efforts: [none, medium]
    prices:
      "example-small":
        - effective_from: 2027-01-01
          input_per_mtok: "999.00"    # placeholder
          output_per_mtok: "999.00"   # placeholder
          currency: USD
```

The names under `models` and `prices` are the provider's own. `models` describes models the provider lists; it does not add any.

To use these prices, tick **Fill missing prices from public sources** in the Discover window: it also applies the prices in your file, and those come first.

## Earlier thinking, for an Ollama server of your own

Some servers read a model's earlier thinking from one message field only. An Ollama server reads `reasoning`. `thinking_field` sends it there, whatever name your client used:

```yaml
providers:
  - id: my-ollama
    name: My Ollama server
    plugin: generic
    base_url: http://ollama:11434/v1
    thinking_field: reasoning
```

The generic type asks for a price when you import a model. Type 0 if it costs you nothing. The hosted **Ollama Cloud** needs no file and no `thinking_field` ([Providers](providers.md#ollama-cloud)).

## A provider with Anthropic's API

Use `plugin: anthropic`. This type reads the model list its own way and refuses `model_list`, so write models and prices by hand. The name and address here are made up.

```yaml
providers:
  - id: example-anthropic
    name: Example (Anthropic API)
    plugin: anthropic
    base_url: https://api.example.com/v1
    models:
      "example-large":
        kind: chat
        context_window: 200000
        max_output_tokens: 32000
        features: [tools]
    prices:
      "example-large":
        - effective_from: 2027-01-01
          input_per_mtok: "999.00"    # placeholder
          output_per_mtok: "999.00"   # placeholder
          currency: USD
```

For this type, the prices in your file apply without ticking anything.

Prices in a file are used when a model is imported. Changing them later does not change imported models: add the new price on the model's page.

## If something is wrong

- **The gateway does not start.** The log (`docker compose logs gateway`) names the file and the field. Fix it and restart.
- **A model has no price.** It cannot be imported without one. Check the paths in `model_list`, or add it under `prices` and tick **Fill missing prices from public sources**. You can also type the price on the model's row.
- **Prices are a million times too high or too low.** `price_per` is wrong. Fix it, restart, and check again before you import. For models already imported, use **Refresh prices** on the provider's row.
- **Test says the key was not checked.** The provider gives its model list without a key, so a wrong key may pass too. Import one model and send it a request.
- **Test reports a 404, or says the server does not list its models.** The address usually lacks `/v1`.
