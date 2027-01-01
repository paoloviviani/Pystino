# Add a provider with a file

For administrators. Use a file when a hosted service, or a server, speaks OpenAI's or Anthropic's API and **Add provider** does not list it. A service with another API cannot be added this way.

The file gives the provider's name, address and type, and how to get its prices. It holds no key. The [provider catalogue](provider-catalogue.md) page describes every field.

## Steps

1. Write the file and put it in `providers.d`, next to `compose.yaml` (or in the folder named by `PYSTINO_PROVIDERS_DIR`). The name ends in `.yaml` or `.yml`.
2. Restart the gateway: `docker compose restart gateway`.
3. On **Providers**, choose **Add provider** and pick your entry under **From your files**.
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

Some providers' model lists give no prices. [models.dev](https://models.dev) is a third party's public list of models and prices, kept by volunteers. It can be late or wrong. `price_source` names the provider's entry there. This example is Groq, whose model list has no prices:

```yaml
providers:
  - id: groq
    name: Groq
    plugin: generic
    base_url: https://api.groq.com/openai/v1
    price_source: models.dev/groq
    models:
      "openai/gpt-oss-20b":
        features: [tools, reasoning]
        reasoning_efforts: [low, medium, high]
```

For another provider, find its id in `https://models.dev/api.json`.

Where a model's price comes from, first match wins:

1. the provider's own model list;
2. `prices` in your file;
3. models.dev;
4. LiteLLM's price file, only if you tick **Fill missing prices from LiteLLM**.

With `price_source`, 2 and 3 apply without ticking anything.

- **Check a price** against the provider's price page before you import. Where it is wrong, write the right one under `prices`: yours wins.
- **A model models.dev does not have** stays unpriced. Add it under `prices`, or type its price when you import it. A model is never taken as free.
- **Long prompts.** Where models.dev lists a higher price for long prompts, that price is used for all prompts.
- **models.dev cannot be read** (it is down, or has no entry with that id): the Discover window says so. Models with a price from the list or your file can still be imported; the others have no price.
- **Refresh prices** on the provider's row uses the list, then your `prices`, then models.dev. It never reads LiteLLM's file. A model that models.dev drops keeps its stored price. If models.dev cannot be read, the refresh fails and changes nothing.

The gateway downloads `https://models.dev/api.json` (about 8 MB) when you discover, import or refresh for such a provider. It sends no key and nothing about your users or your deployment. Allow that address if outgoing traffic is filtered.

## A service that is on no price list

If neither the provider nor models.dev has prices, write the facts and prices yourself. The name and address here are made up, and the prices are placeholders: replace them with the ones on the provider's price page.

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

To use these prices, tick **Fill missing prices from LiteLLM** in the Discover window: it also applies the prices in your file, and those come first.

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
- **A model has no price.** It cannot be imported without one. Check the paths in `model_list`, or add it under `prices` and tick **Fill missing prices from LiteLLM** (no tick needed with `price_source`). You can also type the price on the model's row.
- **Prices are a million times too high or too low.** `price_per` is wrong. Fix it, restart, and check again before you import. For models already imported, use **Refresh prices** on the provider's row.
- **Test says the key was not checked.** The provider gives its model list without a key, so a wrong key may pass too. Import one model and send it a request.
- **Test reports a 404, or says the server does not list its models.** The address usually lacks `/v1`.
