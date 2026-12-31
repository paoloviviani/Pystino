# Bundled accounts

For administrators. With the `authelia` profile on, Authelia, a small identity provider, runs beside the gateway. You manage its users on the console's **Users** page, which creates the login and the gateway account together. With your own provider, accounts live there ([OIDC provider](oidc-generic-provider.md)).

## The bundled Authelia

- Its address is `<origin>/authelia`.
- The gateway and the chat reach it inside the network at `http://authelia:9091/authelia`.
- It signs in the console, agent machines and (deploy kit only) the chat.
- **Password only**, no second factor. For that, use an external provider.
- It needs a **host name with a dot** in `PUBLIC_ORIGIN` and `AUTHELIA_COOKIE_DOMAIN`: with a single-word name such as `myserver` sign-in does not work. The deploy kit also accepts an IP address, with `--tls internal`.

## The Users page

Each row shows the user and, for bundled logins, `sign-in: <login>`, the name they type on the sign-in page. It has **Edit** and a menu with **Disable** or **Enable** and **Delete**.

### Add user

**Add user** asks for email, login, display name and groups. The login is typed at sign-in (lowercase letters, digits, `.`, `_`, `-`) and must be unique. It then shows a **generated password, once**. The groups are console groups; you can change them later.

!!! warning "Passing the password on"

    Share it in person or through a password manager. Authelia cannot force a change at first sign-in: the password keeps working until it is changed. Ask the user to [change it in the console](#changing-your-own-password).

### The edit panel's Actions

| Action | Effect |
|---|---|
| **Reset password** | a new generated password, shown once; the old one stops working |
| **Create sign-in** | a login for a user who has none, such as after switching from an external provider or [break-glass](accounts-recovery.md#break-glass) |
| **Activity** | this user's history |
| **Merge into…** | [merge accounts](accounts-recovery.md#merging-and-deleting-accounts) |

**Disable** cuts access everywhere, including the login, within about a minute, and erases nothing. **Enable** lets the user sign in again and their API keys work again; agent machines must be paired again. **Delete** erases the user everywhere, chat included. With a chat that the gateway cannot call, a user who has signed in [cannot be deleted](accounts-recovery.md#merging-and-deleting-accounts).

### Changing your own password

In the console, open **User profile** and choose **Change password…**. It asks for the current password and a new one of at least 10 characters, and needs no mail. The button is there only for users with a bundled login; with an external provider, the page says that the password is changed there. Users whose groups have no console access cannot use it.

**Sign out everywhere else** also ends the user's other browser sessions and the chat, where signing in then asks for the password again. The user's computers must be paired again. API keys keep working: revoke them on the **API keys** page. An access token that a program already holds works until it expires, within an hour, and a program that can refresh it keeps its access. A browser that Authelia still remembers can also pair a new computer without the password. **Disable** the user to cut all of this off. Without this option, everything stays signed in.

After 5 wrong current passwords in 15 minutes, further attempts are refused until the oldest is 15 minutes old. This limit is separate from the one on Authelia's sign-in page. Changes and wrong attempts are listed under the user's **Activity** (`password.change`, `password.change_failed`).

### Signing in and resetting a password

Users reset a forgotten password from the sign-in page once mail is set up: fill in the `SMTP_*` variables and `AUTHELIA_RESET_PASSWORD_JWT_SECRET` in `.env`. Without both, only an administrator can, with **Reset password**. The same mail settings send quota notices; test them under **Settings → Email** with **Send test**.

### With an external provider

The page still lists, disables and enables users, and offers **Invite** instead: email plus groups, with a ready-to-paste invitation (also sent by mail if configured). The first sign-in claims it by verified email. It expires after 14 days; **Re-invite**, in the row's menu once it has expired, issues it again. Some providers do not send a verified email, and [their users cannot claim an invitation](oidc-generic-provider.md#email_verified-by-provider-and-what-it-means-for-invitations). With the approval [join mode](identity.md#who-may-join), new users wait under *Awaiting approval*: **Approve** them, or **Delete** the request. A deleted user who signs in again waits here again; to keep them out, leave them unapproved. [User sync](oidc-generic-provider.md#user-sync) creates users in advance.
