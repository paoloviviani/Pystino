# Your privacy

Your administrator decides what is hidden from model providers. You can see what was done, and add more protection of your own.

## The Privacy page

| Tab | What it has |
|---|---|
| **Pipelines** | your own pipelines, then the administrators' pipelines that already apply to you (read-only) |
| **Policies** | your own policies |
| **Test** | a test box |
| **Redactions report** | what was hidden from providers in your requests |

## Redactions report

It lists, for each request, how many items of each type were hidden, the mode, which policy found them and where (message, tool result or document). It never stores the values. A request blocked by a rule is listed too. See [the redaction log](redaction-log.md). The old `/console/redactions` address leads here.

## Your own pipelines and policies

A **policy** says what to look for. A **pipeline** says when, and what happens to what the policies find.

- They can only **add** protection: administrators' rules come first. You cannot remove anything they hide or allow something they block.
- In a policy, each entry is either **a known type of data**, picked from a list you can search (only types your administrator made available and the service finds now), or **your own pattern**: a name and a regular expression. A policy only finds; add it to a pipeline to hide or block what it finds.
- A pipeline's rules use your policies or an administrator's policy marked as shared.
- Extractors are only ones you are granted. "Classified as" conditions are for administrators only.
- At most 25 pipelines, 10 policies and 25 entries per policy.
- While your administrator has privacy switched off, nothing is screened, your policies included.

A pipeline rule that blocks makes your own matching requests fail with a 403 naming the rule.

The test box runs the real evaluation on a text or a file's facts, without storing it, up to 30 times a minute.

The kinds, rules and conditions are described in [Privacy pipelines](privacy-routing.md).

## For client developers

`GET /v1/pystino/privacy` tells, per embedding and chat model, what the pipelines in scope do, in a few words ("refuses text where Codenames finds an item", "redacts with Default"). `/api/me/privacy` holds your policies, pipelines and test.
