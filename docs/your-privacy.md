# Your privacy

Your administrator decides what is hidden from model providers. You can see what was done, and add more protection of your own.

## Redactions

The **Redactions** page lists what was hidden from providers in your requests: how many items of each type, the mode, which rule decided and where (message, tool result or document). It never stores the values. A request blocked by a rule is listed too. See [the redaction log](redaction-log.md).

## Your own pipelines

On **Privacy pipelines** you can write pipelines and policies for your own requests, see the administrators' pipelines that already apply to you (read-only), and try them in a test box.

- They can only **add** protection: administrators' rules come first. You cannot remove anything they hide or allow something they block.
- A **policy** says what to look for: your own patterns (regular expressions) and the entity types your administrator made available.
- A **pipeline** says when: its rules use your policies or an administrator's policy marked as shared.
- Extractors are only ones you are granted. "Classified as" conditions are for administrators only.
- At most 25 pipelines, 10 policies and 25 entries per policy.
- While your administrator has privacy switched off, nothing is screened, your policies included.

A pipeline rule that blocks makes your own matching requests fail with a 403 naming the rule.

The test box runs the real evaluation on a text or a file's facts, without storing it, up to 30 times a minute.

The kinds, rules and conditions are on [Privacy pipelines](privacy-routing.md).

## For client developers

`GET /v1/pystino/privacy` tells, per embedding and chat model, what the pipelines in scope do, in a few words ("refuses text where Codenames finds an item", "redacts with Default"). `/api/me/privacy` holds your policies, pipelines and test.
