# Your usage

What you have spent, and on what.

## In the console

| Page | What it shows |
|---|---|
| **Overview** | your quotas, your groups and your API keys, with a link to your usage |
| **Your usage** | spend and tokens per day, and a table by model, provider, group or API key (**Group by**), with each row's share |
| **Your requests** | one line per request: time, group, model, tokens, cost, latency, status. CSV export. No prompt or reply text |
| **Privacy**, **Redactions report** | what was [hidden](your-privacy.md) from providers in your requests |

Money shows three decimals and a real amount never shows as zero (`< €0.001`).

## From a program

- `GET /v1/pystino/usage` returns your spend and the quotas that apply to you, with an API key or a sign-in token.
- `GET /api/me/reports/usage` (signed in to the console) reports by period; `group_by` takes `day`, `model`, `provider` and others, and `split_by` adds a breakdown.
- `GET /api/me/requests` and `/api/me/requests.csv` list your requests, filtered by `period` (or `start` and `end`), `group_id`, `model` and `status`. 50 rows by default, 200 at most; a CSV export holds at most 100,000 rows.

Requests made on [your own provider keys](byok.md) are shown separately (`usage.own_keys`, or `own_keys=true`) and count only towards [quotas you put on those providers or models yourself](your-quotas.md#limit-yourself).

## Usage tags: a session's own cost

Label requests to chat completions, responses and messages with `x-pystino-tag` (printable ASCII, at most 128 characters; a bad label is ignored). Then:

```
GET /v1/pystino/usage/tags?tag=a&tag=b
```

(1 to 100 tags, optionally `since` and `until`) returns for each tag the number of requests, prompt, completion and cached tokens, cost with currency, and first and last time. Only your own requests count; own-key and unfinished ones are left out. Cerea uses this to show the cost of a coding session.

## Billing group

Every request is paid by one group. Change your default in the console; see [Billing groups](billing-groups.md).

## Days and time zone

Reports and calendar quotas cut days in one deployment time zone (`GATEWAY_BILLING_TIMEZONE`, default `Europe/Rome`), stated on every report. A provider's own dashboard usually uses UTC.
