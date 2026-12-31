# Billing groups

For users who belong to more than one group, and for administrators. Every request is paid by exactly one group. That group decides which models you may use, what `GET /v1/models` lists, where the cost lands and which quotas apply.

## One group pays every request

The group is chosen in this order:

1. **`x-bill-to: <group name>`**, only for sign-in tokens. **An API key that sends it is refused.**
2. **The key's group**, fixed when the key was created.
3. **Your default billing group** (on the console's **User profile** page; `PUT /api/me/default-billing-group`).

With no group, the request is refused. A disabled group is refused by name; a group you are not in is refused like one that does not exist. Membership is checked on every request, so leaving a group stops billing it at once.

## What the billing group decides

- **Models:** the group's, your personal grants and public ones. Not those of your other groups.
- **Attribution:** each usage record carries the group, and reports group on it.
- **Quotas:** group quotas apply to every request billed to it. A personal ceiling applies [across all your groups](quotas.md#everyones-own-ceiling-a-global-rule-per-user).

## The default billing group

Your first group becomes your default and stays until you or an administrator change it. If you are in one group only, it is your default. The [default group](groups.md#the-default-group) does not count as a choice: in `users` and one other group you bill the other; with several others and no default, you bill `users`.

## Choosing per request

`GET /v1/billing/groups` lists the groups you may bill, with `is_default`, and which one this request would bill. Send `x-bill-to` for one request; change the default to keep it.

## Machines and agents

A coding agent enrols as you, in one of two modes:

- **Pinned** (default): the group chosen at `galopin enroll` (`--group`) is sent with every request.
- **Following your default** (`galopin enroll --default-group` or `galopin auth group --default`): no group is sent, so one console change moves billing and models for you and every such machine.

`galopin auth group NAME` switches without enrolling again.
