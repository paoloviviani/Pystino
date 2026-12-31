import {
  Badge,
  Button,
  Card,
  Dialog,
  Input,
  Notice,
  Select,
  Spinner,
  SummaryStrip,
  Table,
} from "@llmp/ui";
import type { Column } from "@llmp/ui";
import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { Message } from "../components/Message";
import { OpencodeSetup } from "../components/OpencodeSetup";
import { PageHeader } from "../components/PageHeader";
import { KeyLimitsDialog } from "../components/SelfQuotas";
import { ApiError, loginToShowKey, request } from "../lib/api";
import { formatDate } from "../lib/format";
import { CODE, FORM, PAGE, ROW_ACTIONS, SECRET, SECRET_DETAIL, SECRET_ROW } from "../lib/layout";
import { useDeleteKey, useMintKey, useMyKeys, useRevokeKey } from "../lib/queries";
import { useOptionalToast } from "../lib/toast";
import type { ApiKey, Me, MintedApiKey, ShownApiKey } from "../lib/types";
import { m } from "../paraglide/messages.js";

export function ApiKeys({ me }: { me: Me }) {
  const keys = useMyKeys();
  const [minting, setMinting] = useState(false);
  const [revoking, setRevoking] = useState<ApiKey | null>(null);
  const [deleting, setDeleting] = useState<ApiKey | null>(null);
  const [limiting, setLimiting] = useState<ApiKey | null>(null);
  const [asking, setAsking] = useState<ApiKey | null>(null);
  const canShow = me.api_keys_can_be_shown;
  const allowed = me.capabilities === null || me.capabilities.api_keys;

  // `?show=<id>` is how the sign-in for a key comes back. Taken once and removed
  // from the address at once, so that a reload or a bookmark does not ask again.
  const [searchParams, setSearchParams] = useSearchParams();
  const [showing, setShowing] = useState(() => (canShow ? searchParams.get("show") : null));
  useEffect(() => {
    if (!searchParams.has("show")) return;
    const rest = new URLSearchParams(searchParams);
    rest.delete("show");
    setSearchParams(rest, { replace: true });
  }, [searchParams, setSearchParams]);

  const unshowable =
    canShow &&
    allowed &&
    (keys.data?.items ?? []).some(
      (key) => !key.revoked_at && !isExpired(key) && !key.can_be_shown,
    );

  return (
    <div className={PAGE}>
      <PageHeader
        title={m["api_keys.title"]()}
        subtitle={
          canShow ? m["overview.keys_description_shown_again"]() : m["overview.keys_description"]()
        }
      />

      <Card flush>
        {keys.isPending ? (
          <Spinner />
        ) : (
          <>
            {me.capabilities !== null && !me.capabilities.api_keys ? (
              <div className="p-5">
                <Notice
                  tone="warn"
                  title={m["overview.keys.denied_title"]()}
                >
                  {m["overview.keys.denied_body"]()}
                </Notice>
              </div>
            ) : (
              <div className="px-5 py-3">
                <SummaryStrip
                  headline={m["overview.keys.count"]({ count: (keys.data?.items ?? []).length })}
                  detail={
                    (keys.data?.items ?? []).length === 0
                      ? m["overview.keys.none_yet"]()
                      : m["overview.keys.working"]({
                          count: (keys.data?.items ?? []).filter(
                            (key) => !key.revoked_at && !isExpired(key),
                          ).length,
                        })
                  }
                  actions={
                    <Button variant="primary" onClick={() => setMinting(true)}>
                      {m["overview.keys.new_key"]()}
                    </Button>
                  }
                />
              </div>
            )}

            {unshowable && (
              <p className="px-5 pb-3 text-control text-ink-muted">
                {m["api_keys.show.unshowable"]()}
              </p>
            )}

            <Table
              stack
              columns={keyColumns(
                setRevoking,
                setDeleting,
                setLimiting,
                canShow && allowed ? setAsking : null,
              )}
              rows={keys.data?.items ?? []}
              rowKey={(key) => key.id}
              empty={m["overview.keys.empty"]()}
            />
          </>
        )}
      </Card>

      <Card title={m["overview.opencode_card"]()}>
        <OpencodeSetup />
      </Card>

      <MintKeyDialog open={minting} me={me} onClose={() => setMinting(false)} />
      <RevokeKeyDialog apiKey={revoking} onClose={() => setRevoking(null)} />
      <DeleteKeyDialog apiKey={deleting} onClose={() => setDeleting(null)} />
      <KeyLimitsDialog apiKey={limiting} onClose={() => setLimiting(null)} />
      <AskShowDialog apiKey={asking} onClose={() => setAsking(null)} />
      {showing !== null && <ShownKeyDialog keyId={showing} onClose={() => setShowing(null)} />}
    </div>
  );
}

function MintKeyDialog({
  open,
  me,
  onClose,
}: {
  open: boolean;
  me: Me;
  onClose: () => void;
}) {
  const mint = useMintKey();
  const toast = useOptionalToast();
  const [name, setName] = useState("");
  const [groupId, setGroupId] = useState("");
  const [expiry, setExpiry] = useState("");
  // Held here and nowhere else. Not in the query cache, not in the key list:
  // this is the only copy that will ever exist and it dies with the dialog.
  const [minted, setMinted] = useState<MintedApiKey | null>(null);

  const close = () => {
    setMinted(null);
    setName("");
    setGroupId("");
    setExpiry("");
    mint.reset();
    onClose();
  };

  const submit = () =>
    mint.mutate(
      {
        name: name.trim(),
        billing_group_id: groupId === "" ? null : groupId,
        expires_in_days: expiry === "" ? null : Number(expiry),
      },
      {
        onSuccess: (created) => {
          setMinted(created);
          // The dialog shows the secret itself; the toast is for after "Done",
          // when the dialog is gone and the list has quietly grown.
          toast?.add({ title: m["overview.mint.toast_created"](), type: "success" });
        },
        onError: () => toast?.add({ title: m["overview.mint.toast_failed"](), type: "error" }),
      },
    );

  return (
    <Dialog
      open={open}
      title={minted ? m["overview.mint.title_minted"]() : m["overview.mint.title"]()}
      onClose={close}
      footer={
        minted ? (
          <Button variant="primary" onClick={close}>
            {m["overview.mint.done"]()}
          </Button>
        ) : (
          <>
            <Button onClick={close}>{m["overview.mint.cancel"]()}</Button>
            <Button variant="primary" busy={mint.isPending} onClick={submit}>
              {m["overview.mint.create"]()}
            </Button>
          </>
        )
      }
    >
      {minted ? (
        <MintedSecret minted={minted} canShowAgain={me.api_keys_can_be_shown} />
      ) : (
        <div className={FORM}>
          {mint.error ? (
            <Notice tone="danger">
              {/* i18n: server text — the API's own error message. */}
              {mint.error instanceof Error ? mint.error.message : m["overview.unknown_error"]()}
            </Notice>
          ) : null}

          <Input
            label={m["overview.mint.name"]()}
            value={name}
            onChange={(event) => setName(event.target.value)}
            placeholder={m["overview.mint.name_placeholder"]()}
            hint={m["overview.mint.name_hint"]()}
          />

          <Select
            label={m["overview.mint.billing_group"]()}
            value={groupId}
            onChange={(event) => setGroupId(event.target.value)}
            hint={m["overview.mint.billing_group_hint"]()}
          >
            {/* Empty means "resolve at request time", so the key follows a later
                change of default rather than pinning today's answer. */}
            <option value="">
              {me.default_billing_group
                ? m["overview.mint.default_group_current"]({ group: me.default_billing_group.name })
                : m["overview.mint.default_group"]()}
            </option>
            {me.groups.map((group) => (
              <option key={group.id} value={group.id}>
                {group.name}
              </option>
            ))}
          </Select>

          {/* The API refuses this case with a sentence worth reading, but saying
              it before the click is better than after. */}
          {groupId === "" && me.default_billing_group === null && (
            <Notice tone="warn">{m["overview.mint.no_default_warning"]()}</Notice>
          )}

          <Select
            label={m["overview.mint.expires"]()}
            value={expiry}
            onChange={(event) => setExpiry(event.target.value)}
            hint={m["overview.mint.expires_hint"]()}
          >
            <option value="">{m["overview.mint.expires.never"]()}</option>
            <option value="1">{m["overview.mint.expires.1"]()}</option>
            <option value="7">{m["overview.mint.expires.7"]()}</option>
            <option value="30">{m["overview.mint.expires.30"]()}</option>
            <option value="90">{m["overview.mint.expires.90"]()}</option>
            <option value="365">{m["overview.mint.expires.365"]()}</option>
          </Select>
        </div>
      )}
    </Dialog>
  );
}

/** The secret, selectable, with a button that copies it. */
function SecretRow({ secret }: { secret: string }) {
  const [copied, setCopied] = useState<boolean | null>(null);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(secret);
      setCopied(true);
    } catch {
      // Denied permission, or no clipboard API on an insecure origin. The
      // secret is selectable text either way, so this is a downgrade rather
      // than a failure — but it has to say so, or the reader closes the dialog
      // believing they have it.
      setCopied(false);
    }
  };

  return (
    <>
      <div className={SECRET_ROW}>
        <code className={SECRET}>{secret}</code>
        <Button onClick={copy}>
          {copied ? m["overview.minted.copied"]() : m["overview.minted.copy"]()}
        </Button>
      </div>
      {copied === false && (
        // Warn ink, small — a caveat about the fallback, not the failure itself.
        <p className="text-body text-warn">{m["overview.minted.clipboard"]()}</p>
      )}
    </>
  );
}

/**
 * The secret, at creation.
 *
 * Unless the deployment keeps a copy to show again, the gateway stores a hash,
 * so this cannot be re-read, re-sent or recovered: losing it means minting
 * another. That is worth stating plainly at the moment it can still be acted
 * on, rather than discovered later.
 */
function MintedSecret({ minted, canShowAgain }: { minted: MintedApiKey; canShowAgain: boolean }) {
  return (
    <>
      <Notice tone="warn" title={m["overview.minted.copy_title"]()}>
        {canShowAgain
          ? m["overview.minted.copy_body_shown_again"]()
          : m["overview.minted.copy_body"]()}
      </Notice>

      <SecretRow secret={minted.secret} />

      <p className={SECRET_DETAIL}>
        <Message
          message={minted.expires_at ? m["overview.minted.detail_expires"] : m["overview.minted.detail_never"]}
          markup={{ code: (children) => <code className={CODE}>{children}</code> }}
          inputs={{
            group: minted.billing_group?.name ?? m["overview.minted.group_fallback"](),
            date: minted.expires_at ? formatDate(minted.expires_at) : "",
          }}
        />
      </p>

      <OpencodeSetup heading={m["overview.minted.next_heading"]()} />
    </>
  );
}

/** Says what comes next before the browser leaves for the identity provider. */
function AskShowDialog({ apiKey, onClose }: { apiKey: ApiKey | null; onClose: () => void }) {
  return (
    <Dialog
      open={apiKey !== null}
      title={m["api_keys.show.ask_title"]({
        name: apiKey?.name || m["overview.revoke.title_fallback"](),
      })}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>{m["api_keys.show.cancel"]()}</Button>
          <Button variant="primary" onClick={() => apiKey && loginToShowKey(apiKey.id)}>
            {m["api_keys.show.continue"]()}
          </Button>
        </>
      }
    >
      <p>{m["api_keys.show.ask_body"]()}</p>
    </Dialog>
  );
}

/**
 * The key, after signing in again.
 *
 * The secret lives in this component's state and nowhere else: a plain request
 * rather than a query or a mutation, both of which keep what they fetched.
 */
function ShownKeyDialog({ keyId, onClose }: { keyId: string; onClose: () => void }) {
  const [secret, setSecret] = useState<string | null>(null);
  const [error, setError] = useState<Error | null>(null);
  // Asked once: StrictMode runs effects twice, and each request shows the key
  // and writes an audit entry. The first answer also removes the proof cookie.
  const asked = useRef(false);
  useEffect(() => {
    if (asked.current) return;
    asked.current = true;
    request<ShownApiKey>(`/api/me/keys/${encodeURIComponent(keyId)}/show`, {
      method: "POST",
    }).then(
      (shown) => setSecret(shown.secret),
      (failed: Error) => setError(failed),
    );
  }, [keyId]);

  return (
    <Dialog
      open
      title={m["api_keys.show.title"]()}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>{m["api_keys.show.close"]()}</Button>
          {/* Offered, never automatic: a provider that cannot confirm the
              sign-in would send the browser round for ever. */}
          {error instanceof ApiError && error.code === "sign_in_again" && (
            <Button variant="primary" onClick={() => loginToShowKey(keyId)}>
              {m["api_keys.show.sign_in_again"]()}
            </Button>
          )}
        </>
      }
    >
      {error ? (
        // i18n: server text, the API's own error message.
        <Notice tone="danger">{error.message}</Notice>
      ) : secret !== null ? (
        <SecretRow secret={secret} />
      ) : (
        <Spinner />
      )}
    </Dialog>
  );
}

/**
 * Revoking is permanent and immediate, so it asks first.
 *
 * The key is not deleted — the usage ledger references it, and removing it
 * would turn historical spend into an unattributable row. So the bill is
 * unaffected, which is the part worth saying out loud: the reader is about to
 * break something running, not about to lose their records.
 */
function RevokeKeyDialog({ apiKey, onClose }: { apiKey: ApiKey | null; onClose: () => void }) {
  const revoke = useRevokeKey();
  const toast = useOptionalToast();

  return (
    <Dialog
      open={apiKey !== null}
      title={m["overview.revoke.title"]({
        name: apiKey?.name || m["overview.revoke.title_fallback"](),
      })}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>{m["overview.revoke.cancel"]()}</Button>
          <Button
            variant="danger"
            busy={revoke.isPending}
            onClick={() =>
              apiKey &&
              revoke.mutate(apiKey.id, {
                onSuccess: () => {
                  toast?.add({ title: m["overview.revoke.toast_done"](), type: "success" });
                  onClose();
                },
                onError: () =>
                  toast?.add({ title: m["overview.revoke.toast_failed"](), type: "error" }),
              })
            }
          >
            {m["overview.revoke.confirm"]()}
          </Button>
        </>
      }
    >
      {revoke.error ? (
        <Notice tone="danger">
          {/* i18n: server text — the API's own error message. */}
          {revoke.error instanceof Error ? revoke.error.message : m["overview.unknown_error"]()}
        </Notice>
      ) : null}
      <p>
        <Message
          message={m["overview.revoke.body"]}
          markup={{ code: (children) => <code className={CODE}>{children}</code> }}
          inputs={{ prefix: apiKey?.prefix ?? "" }}
        />
      </p>
      <p className={SECRET_DETAIL}>{m["overview.revoke.spend_note"]()}</p>
    </Dialog>
  );
}

/**
 * Deleting is permanent, so it asks first, and it says what is actually lost.
 *
 * Not the spend: usage rows carry the person and group they were billed to and
 * keep them. What is lost is this key's label on those rows in the per-key
 * breakdown, and any last-used date — the audit trail is the part a delete
 * trades away for a shorter list, and the dialog is where that trade is named
 * rather than discovered afterwards.
 */
function DeleteKeyDialog({ apiKey, onClose }: { apiKey: ApiKey | null; onClose: () => void }) {
  const del = useDeleteKey();
  const toast = useOptionalToast();

  return (
    <Dialog
      open={apiKey !== null}
      title={m["overview.delete.title"]({
        name: apiKey?.name || m["overview.delete.title_fallback"](),
      })}
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>{m["overview.delete.cancel"]()}</Button>
          <Button
            variant="danger"
            busy={del.isPending}
            onClick={() =>
              apiKey &&
              del.mutate(apiKey.id, {
                onSuccess: () => {
                  toast?.add({ title: m["overview.delete.toast_done"](), type: "success" });
                  onClose();
                },
                onError: () =>
                  toast?.add({ title: m["overview.delete.toast_failed"](), type: "error" }),
              })
            }
          >
            {m["overview.delete.confirm"]()}
          </Button>
        </>
      }
    >
      {del.error ? (
        <Notice tone="danger">
          {/* i18n: server text — the API's own error message. */}
          {del.error instanceof Error ? del.error.message : m["overview.unknown_error"]()}
        </Notice>
      ) : null}
      <p>
        <Message
          message={m["overview.delete.body"]}
          markup={{ code: (children) => <code className={CODE}>{children}</code> }}
          inputs={{ prefix: apiKey?.prefix ?? "" }}
        />
      </p>
      <p className={SECRET_DETAIL}>{m["overview.delete.history_note"]()}</p>
    </Dialog>
  );
}

const keyColumns = (
  onRevoke: (key: ApiKey) => void,
  onDelete: (key: ApiKey) => void,
  onLimits: (key: ApiKey) => void,
  onShow: ((key: ApiKey) => void) | null,
): Column<ApiKey>[] => [
  {
    key: "name",
    header: m["overview.key_column.name"](),
    render: (key) => key.name || <em>{m["overview.unnamed"]()}</em>,
  },
  {
    key: "prefix",
    header: m["overview.key_column.prefix"](),
    render: (key) => <code className={CODE}>{key.prefix}</code>,
  },
  {
    key: "group",
    header: m["overview.key_column.billing_group"](),
    render: (key) => key.billing_group?.name ?? m["overview.key_column.group_fallback"](),
  },
  {
    key: "status",
    header: m["overview.key_column.status"](),
    render: (key) =>
      key.revoked_at ? (
        <Badge tone="danger">{m["overview.key_badge.revoked"]()}</Badge>
      ) : isExpired(key) ? (
        <Badge tone="warn">{m["overview.key_badge.expired"]()}</Badge>
      ) : (
        <Badge tone="ok">{m["overview.key_badge.active"]()}</Badge>
      ),
  },
  {
    key: "used",
    header: m["overview.key_column.last_used"](),
    render: (key) => (key.last_used_at ? formatDate(key.last_used_at) : m["overview.key_column.never"]()),
  },
  {
    key: "actions",
    header: "",
    // Revoke is offered only while it means something; delete is offered
    // always, because pruning dead keys out of the list is the point of
    // having it — a revoked entry is exactly the clutter in question.
    render: (key) => (
      <div className={ROW_ACTIONS}>
        {onShow && key.can_be_shown && (
          <Button variant="ghost" onClick={() => onShow(key)}>
            {m["api_keys.show.action"]()}
          </Button>
        )}
        {key.revoked_at ? null : (
          <Button variant="ghost" onClick={() => onLimits(key)}>
            {m["overview.key_action.limits"]()}
          </Button>
        )}
        {key.revoked_at ? null : (
          <Button variant="ghost" tone="danger" onClick={() => onRevoke(key)}>
            {m["overview.key_action.revoke"]()}
          </Button>
        )}
        <Button variant="ghost" tone="danger" onClick={() => onDelete(key)}>
          {m["overview.key_action.delete"]()}
        </Button>
      </div>
    ),
  },
];

function isExpired(key: ApiKey): boolean {
  return key.expires_at !== null && new Date(key.expires_at) < new Date();
}
