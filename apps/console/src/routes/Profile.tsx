import { Badge, Button, Card, Notice, Select } from "@llmp/ui";
import { useState } from "react";
import { AboutServer } from "../components/AboutServer";
import { ChangePasswordDialog } from "../components/ChangePasswordDialog";
import { PageHeader } from "../components/PageHeader";
import { PAGE } from "../lib/layout";
import { useSetDefaultBillingGroup } from "../lib/queries";
import { useOptionalToast } from "../lib/toast";
import type { Me } from "../lib/types";
import { m } from "../paraglide/messages.js";

/** Who you are: your account, your groups and your password. */
export function Profile({ me }: { me: Me }) {
  return (
    <div className={PAGE}>
      <PageHeader title={m["profile.title"]()} />

      <Card>
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium">
            {me.display_name || me.email || m["shell.signed_in"]()}
          </span>
          {me.is_admin && <Badge tone="accent">{m["shell.administrator"]()}</Badge>}
        </div>
        {me.email && <p className="mt-1 break-all text-body text-ink-muted">{me.email}</p>}
      </Card>

      <BillingGroup me={me} />
      <Password me={me} />
      <Groups me={me} />

      {/* Which source tree this UI was built from, so a stale deploy can be
          seen. Baked at build time (Dockerfile CONSOLE_BUILD_SHA); "unknown"
          means built by hand without it, and the gateway's startup log still
          says which files are actually served. */}
      <AboutServer>
        <p>{m["profile.build"]({ sha: import.meta.env.VITE_CONSOLE_BUILD_SHA ?? "unknown" })}</p>
      </AboutServer>
    </div>
  );
}

/**
 * Which of the user's groups pays when a request names none.
 *
 * `PUT /api/me/default-billing-group` (ADR 0061) refuses a group the caller
 * does not belong to, so only `me.groups` is offered, with no second check.
 */
function BillingGroup({ me }: { me: Me }) {
  const setDefault = useSetDefaultBillingGroup();
  const toast = useOptionalToast();
  const [error, setError] = useState<string | null>(null);
  const current = me.default_billing_group;
  // Saved by a button, not on change: arrow keys step through a closed select.
  const [picked, setPicked] = useState<string | null>(null);

  // The groups card already says that there is none.
  if (me.groups.length === 0) return null;

  // With one group that is already the default there is nothing to choose.
  if (current && me.groups.length === 1) {
    return (
      <Card title={m["profile.billing.title"]()}>
        <p className="font-medium [overflow-wrap:anywhere]">{current.name}</p>
        <p className="mt-1 text-dense text-ink-muted">{m["profile.billing.only"]()}</p>
      </Card>
    );
  }

  const shown = picked ?? current?.id ?? "";

  const save = () => {
    setError(null);
    setDefault.mutate(
      { group_id: shown },
      {
        onSuccess: () => {
          // A group picked while this one was saving stays picked.
          setPicked((now) => (now === shown ? null : now));
          toast?.add({ title: m["profile.billing.set"](), type: "success" });
        },
        onError: (caught: unknown) =>
          // i18n: server text — the API's own error message.
          setError(
            caught instanceof Error ? caught.message : m["profile.billing.unknown_error"](),
          ),
      },
    );
  };

  return (
    <Card title={m["profile.billing.title"]()}>
      {error && (
        <div className="mb-3">
          <Notice tone="danger" title={m["profile.billing.error_title"]()}>
            {error}
          </Notice>
        </div>
      )}
      <form
        className="flex max-w-md flex-col items-start gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          save();
        }}
      >
        <div className="w-full">
          <Select
            label={m["profile.billing.title"]()}
            hideLabel
            hint={m["profile.billing.hint"]()}
            value={shown}
            onChange={(event) => setPicked(event.target.value)}
          >
            {!current && (
              <option value="" disabled>
                {m["profile.billing.placeholder"]()}
              </option>
            )}
            {me.groups.map((group) => (
              <option key={group.id} value={group.id}>
                {group.name}
              </option>
            ))}
          </Select>
        </div>
        <Button
          type="submit"
          disabled={setDefault.isPending || shown === "" || shown === current?.id}
        >
          {m["profile.billing.save"]()}
        </Button>
      </form>
    </Card>
  );
}

/** Where an issuer lives, or null for one that is not a web address. */
function providerHost(issuer: string): string | null {
  try {
    return new URL(issuer).host || null;
  } catch {
    return null;
  }
}

/**
 * Only a login in the bundled Authelia has a password this console can change.
 * Any other is changed at the sign-in provider, shown by its address: the name
 * the gateway stores for a provider is an internal one ("default").
 */
function Password({ me }: { me: Me }) {
  const [changing, setChanging] = useState(false);
  const provider = providerHost(me.issuer);

  return (
    <Card title={m["profile.password.title"]()}>
      {me.bundled_login ? (
        <>
          <Button onClick={() => setChanging(true)}>{m["profile.change_password"]()}</Button>
          <ChangePasswordDialog me={me} open={changing} onClose={() => setChanging(false)} />
        </>
      ) : (
        <p className="text-body text-ink-muted [overflow-wrap:anywhere]">
          {provider
            ? m["profile.password.managed_by"]({ provider })
            : m["profile.password.managed"]()}
        </p>
      )}
    </Card>
  );
}

/** The user's groups. */
function Groups({ me }: { me: Me }) {
  return (
    <Card title={m["profile.groups.title"]()}>
      {me.groups.length === 0 ? (
        <p className="text-body text-ink-muted">{m["profile.groups.none"]()}</p>
      ) : (
        <ul className="flex flex-col divide-y divide-line-quiet">
          {me.groups.map((group) => (
            <li
              key={group.id}
              className="min-w-0 py-2 [overflow-wrap:anywhere] first:pt-0 last:pb-0"
            >
              <span className="font-medium">{group.name}</span>
              {group.description && (
                <p className="text-dense text-ink-muted">{group.description}</p>
              )}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
