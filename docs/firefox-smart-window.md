# Firefox Smart Window

Smart Window is Firefox's window with a built-in AI assistant. It can use a model from your gateway in place of Mozilla's, so its requests count towards your usage and quotas and follow the gateway's privacy rules.

Checked with Firefox 162. Mozilla offers Smart Window in some countries only, asks you to sign in with a Mozilla account, and warns that it may not work as expected with a custom model.

## What you need

- **An API key**, from the console's **API keys** page ([API keys](byok.md#api-keys)). Create one for Firefox only, so that you can give it [its own quota](your-quotas.md#limit-yourself) and revoke it alone.
- **A chat model** you may use, by its name in `GET /v1/models`. An [alias](model-aliases.md) works too. It must support tool calls: Firefox offers the assistant tools to read your tabs, pages and history. Choose one with room for long prompts: in our check, Firefox sent about 42,000 characters of instructions and tool descriptions with each chat message, before any page text.
- **An `https` address.** Firefox does not save a plain `http` address, except on `localhost`.

## Set it up

1. In Firefox, open **Settings > AI controls** and choose **Smart Window settings**. If you see **Get started** there instead, turn Smart Window on first.
2. Under **Model** (**Assistant model** in some versions), choose **Custom: Use your own LLM**.
3. Fill in:

    | Field | Value |
    |---|---|
    | Model name | the model's name, such as `my-model` |
    | Model endpoint | your gateway's address with `/v1`, such as `https://pystino.example.org/v1` |
    | API key or auth token | your key (`gwk_…`) |

4. Press **Save**, then start a new chat in a Smart Window.

The request appears in the console under **Your requests**.

## What Firefox sends to the gateway

Firefox uses the custom model for more than your chat messages, and every request is charged like any other. Among others:

- **Suggestions.** When you open a page with the assistant's sidebar open, Firefox can ask for questions to suggest. That request carries the page's title and address, before you ask anything. Turning off **Open assistant automatically** in the Smart Window settings makes these fewer.
- **Chat titles.** Each new chat makes one more request, to name it.
- **Memories.** Firefox can build memories from your chats and from your browsing, in ordinary windows too. To stop it, turn off **Learn from chats** and **Learn from browsing** in the Smart Window settings.
- **What the assistant reads.** The tabs, pages and history it looks up for an answer become part of the chat.
- **Other features.** Naming groups of tabs sends the tabs' titles; help with filling in a form sends text from the page and from related tabs.

[Your privacy](your-privacy.md) explains how to see what was hidden from the model's provider, and how to hide more.

The assistant's web search does not use the gateway: Firefox sends those searches to Mozilla's service. The results it reads then reach the gateway as part of the chat.

## If it does not answer

Firefox shows a status number, not the gateway's explanation:

| Firefox shows | Likely cause |
|---|---|
| `HTTP 401` | the key is wrong, expired or revoked |
| `HTTP 403` | a [privacy rule](your-privacy.md#your-own-pipelines-and-policies) blocked the content, or your account may not use API keys |
| `HTTP 404` | the model's name is wrong, you may not use that model with this key, or the endpoint lacks `/v1` |
| `HTTP 429` | a [quota](your-quotas.md#when-a-quota-runs-out) is used up, or too many requests; **Try Again** helps only for the second |

To go back to Mozilla's models, choose another one under **Model**, and revoke the key if you no longer need it.
