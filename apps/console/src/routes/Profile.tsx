import { Badge, Button, Card, Notice } from "@llmp/ui";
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
  const [changingPassword, setChangingPassword] = useState(false);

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

      <Groups me={me} />

      {/* Only a login in the bundled Authelia has a password this console can
          change; any other provider's is changed there. */}
      {me.bundled_login && (
        <div>
          <Button onClick={() => setChangingPassword(true)}>
            {m["profile.change_password"]()}
          </Button>
          <ChangePasswordDialog
            me={me}
            open={changingPassword}
            onClose={() => setChangingPassword(false)}
          />
        </div>
      )}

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
 * The user's groups, and which one is billed by default.
 *
 * `PUT /api/me/default-billing-group` (ADR 0061) refuses a group the caller
 * does not belong to, so only `me.groups` is offered, with no second check.
 */
function Groups({ me }: { me: Me }) {
  const setDefault = useSetDefaultBillingGroup();
  const toast = useOptionalToast();
  const [error, setError] = useState<string | null>(null);
  const defaultId = me.default_billing_group?.id;
  // With one group that is already the default there is nothing to choose.
  const canChoose = me.groups.length > 1 || me.default_billing_group === null;

  const choose = (groupId: string) => {
    setError(null);
    setDefault.mutate(
      { group_id: groupId },
      {
        onSuccess: () =>
          toast?.add({ title: m["profile.billing.set"](), type: "success" }),
        onError: (caught: unknown) =>
          // i18n: server text — the API's own error message.
          setError(
            caught instanceof Error ? caught.message : m["profile.billing.unknown_error"](),
          ),
      },
    );
  };

  return (
    <Card title={m["profile.groups.title"]()}>
      {error && (
        <div className="mb-3">
          <Notice tone="danger" title={m["profile.billing.error_title"]()}>
            {error}
          </Notice>
        </div>
      )}
      {me.groups.length === 0 ? (
        <p className="text-body text-ink-muted">{m["profile.groups.none"]()}</p>
      ) : (
        <ul className="flex flex-col divide-y divide-line-quiet">
          {me.groups.map((group) => (
            <li
              key={group.id}
              className="flex flex-wrap items-center justify-between gap-2 py-2 first:pt-0 last:pb-0"
            >
              <div className="min-w-0 [overflow-wrap:anywhere]">
                <span className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">{group.name}</span>
                  {group.id === defaultId && <Badge>{m["profile.billing.badge"]()}</Badge>}
                </span>
                {group.description && (
                  <p className="text-dense text-ink-muted">{group.description}</p>
                )}
              </div>
              {canChoose && group.id !== defaultId && (
                <Button
                  variant="ghost"
                  disabled={setDefault.isPending}
                  aria-label={m["profile.billing.choose_aria"]({ group: group.name })}
                  onClick={() => choose(group.id)}
                >
                  {m["profile.billing.choose"]()}
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}
