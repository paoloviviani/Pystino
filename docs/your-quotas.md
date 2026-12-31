# Your quotas

A quota limits requests, tokens, cost or web searches over a period. Every quota that matches a request must have room. The **Quotas** page shows each one that applies to you, what you have used (hatched: reserved by requests still running) and, on a shared one, its total.

## When a quota runs out

A spent quota answers 429 with `code: quota_exceeded` and `retry-after`, in seconds. A plain rate limit is `rate_limited` instead: waiting helps for that one.

```
Quota exceeded. global per user limit of 20 cost per month on Anthropic exceeded (current 20.4)
```

A quota can be passed by the request that crosses it: the *next* one is refused. A calendar quota frees up at the period's end; a rolling one as old usage leaves the window. An administrator can reset one.

A refusal about a provider or model limit is normally final, even for an [alias](model-aliases.md) with other targets ([exceptions](model-aliases.md#quotas-and-aliases)).

## Limit yourself

You can cap yourself, or one of your API keys, in the console:

- **Add a quota** on the **Quotas** page, for yourself;
- **Quotas** on an active key on the **API keys** page, for that key.

Choose what to limit, the period (rolling or calendar), the limit, and optionally one model or one provider. That is a model or provider granted to you or, with the `byok` capability, one of [your own](byok.md#your-own-providers) (`my/<name>` for a model). A provider you reach only through an alias is not offered.

Your own quotas can only tighten: the administrators' still apply. They are marked **Yours**, and you can change the limit or delete them. To change the period or filter, delete and add again. At most 20.

Use of your own providers counts only in a quota that names that provider or model: a quota without one leaves it out, like the administrators' quotas do. A cost limit there needs [prices](byok.md#your-own-providers) on the model, unless the provider reports its own; without either the cost is zero and the limit is never reached.

The API is `POST /api/me/limits` (`api_key_id` for a key, `model_id` or `model_name` for a model), `PATCH` and `DELETE /api/me/limits/{id}`, and `GET /api/me/keys/{id}/limits`.

## Emails

Where mail is configured, **Email me when this reaches…** under a quota sends you a notice at the level you choose.
