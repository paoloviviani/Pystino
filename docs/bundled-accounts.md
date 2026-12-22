# Bundled accounts

With the `authelia` profile, Authelia runs beside the gateway, and you manage its users on the console's **Users** page, which creates the login and the gateway account together. With your own provider, accounts live there ([OIDC provider](oidc-generic-provider.md)).

## The bundled Authelia

- Its address is `<origin>/authelia`.
- The gateway and the chat reach it inside the network at `http://authelia:9091/authelia`.
- It signs in the console, agent machines and (deploy kit only) the chat.
- **Password only**, no second factor. For that, use an external provider.
- `deploy/` needs a **host name with a dot** (browsers reject its cookie otherwise). The deploy kit also accepts an IP address with `--tls internal`, but not a single-word name.

## The Users page

Each row shows the user and, for bundled logins, `sign-in: <login>`. It has **Edit**, **Disable**/**Enable** and **Delete**.

### Add user

**Add user** asks for email, login, display name and groups. The login is typed at sign-in (lowercase letters, digits, `.`, `_`, `-`) and must be unique. It then shows a **one-time password, once**.

!!! warning "Passing the password on"

    Share it over a one-time channel. Authelia cannot force a change at first sign-in, so ask the user to change it with the reset link (needs SMTP).

### The edit panel's Actions

| Action | Effect |
|---|---|
| **Reset password** | a new one-time password; the old stops working |
| **Create sign-in** | a login for a user who has none, such as after switching from an external provider or [break-glass](accounts-recovery.md#break-glass) |
| **Activity** | this user's history |
| **Merge into…** | [merge accounts](accounts-recovery.md#merging-and-deleting-accounts) |

**Disable** cuts access everywhere, including the login, without erasing. **Delete** erases the user everywhere, chat included.

### Signing in and resetting a password

On the deploy kit with `SMTP_*` set, users reset their own password from the sign-in page. Without SMTP, and in this repository's `deploy/`, only an administrator can, with a one-time password.

### With an external provider

The page still lists, disables and enables users, and offers **Invite** instead: email plus groups, with a ready-to-paste invitation (also sent by mail if configured). The first sign-in claims it by verified email. It expires after 14 days; **Re-invite** re-issues it. With the approval [join mode](identity.md#who-may-join), new users wait under *Awaiting approval* with **Approve** and **Reject**. [User sync](oidc-generic-provider.md#user-sync) creates users in advance.
