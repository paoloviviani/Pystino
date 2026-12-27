# Images

For developers, and for administrators who price image models. `POST /v1/images/generations` serves models of kind **image**, in OpenAI's JSON shape: `n` from 1 to 10, `size` as `WxH`. The prompt is redacted and `revised_prompt` restored; the pictures are not inspected. Image editing and variations are not served.

The provider's `data` comes back as sent, and your `response_format` is forwarded as sent. If a provider answers with a `url` (often short-lived) and you need bytes, ask for `response_format: "b64_json"` or download the link. Some providers reject the field.

## Price of an image

A model is priced per picture or, for providers that report token usage, per token. With a rate per image or per size, leave both token rates empty.

| Price field | Meaning |
|---|---|
| `per_image` | one picture |
| `per_image_by_size` | a rate for a given size, such as `{"1792x1024": "0.08"}`; it wins over the others |
| `per_extra_megapixel` | added for each megapixel above the first |

```
per_image + max(0, megapixels - 1) × per_extra_megapixel      megapixels = W × H / 1,000,000
```

So 1536×1024 at 0.013 plus 0.001 per extra megapixel costs 0.013572864. The megapixels are the provider's measured figure when it reports one, else they come from the size. The amount reserved before the call uses the flat rate when you name no size; the final cost uses what came back.

**A provider may deliver a smaller picture than the size you asked for**, and still report your size. Where it reports the megapixels, you are billed for those.

## Image models with no price

A model with no rate per image or per size, and token rates of zero, is flagged **Needs a price** in the model list and generates pictures for free. This can happen to older imports. Set a price on the model's page. A rate of 0 per image is a price, so the model is not flagged; any other rate it has is still charged. Discovery sets it for a model the provider lists with token rates of zero and no per-image rate, so check such a model against your invoice.

## Cortecs

Choose the **Image-Gen** type when discovering. `output_cost_per_image` becomes `per_image` and `output_cost_per_additional_megapixel` becomes `per_extra_megapixel`. A model without a per-image rate, and with token rates of zero, is imported at 0 per image.
