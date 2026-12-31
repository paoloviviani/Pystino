import {
  Badge,
  Button,
  Card,
  Dialog,
  Disclosure,
  FieldGroup,
  Input,
  Notice,
  Select,
  Spinner,
  Table,
  RowActions,
} from "@llmp/ui";
import type { Column } from "@llmp/ui";
import { useState } from "react";
import { Link } from "react-router";
import { ModelAccess } from "../components/ModelAccess";
import { PageHeader } from "../components/PageHeader";
import {
  useAliases,
  useCreateAlias,
  useDeleteAlias,
  useModels,
  useRoutingSettings,
  useUpdateAlias,
  useUpdateRoutingSettings,
} from "../lib/admin";
import type { RoutingSettings } from "../lib/admin";
import { BESIDE_FIELD, CHIPS, CODE, FORM, FORM_ROW, MUTED, PAGE, ROW_ACTIONS } from "../lib/layout";
import { Message } from "../components/Message";
import { m } from "../paraglide/messages.js";
import type { AdminAlias, AliasTarget, AliasUnavailableReason, ModelKind } from "../lib/types";
import { useOptionalToast } from "../lib/toast";

/**
 * The Routing tab: the aliases an administrator has defined (ADR 0101).
 *
 * Separate from the catalogue on purpose. A model has a provider, an upstream
 * name and a price; an alias has none of those and a target instead, and every
 * column the Models screen renders would be empty or wrong for one. What they
 * *do* share is the mechanism that matters — `is_public` and the group and user
 * grants — so this screen reuses the model page's visibility controls rather
 * than growing a second set that would drift from the first.
 *
 * What an administrator is looking at here is the one thing the feature makes
 * possible that they could not do before: offer a model under terms different
 * from the model's own. That is why the target is the prominent column and the
 * access summary is beside it rather than buried in a page.
 */

/** Message functions, not strings: the table is built once, at import. */
const REASONS: Record<AliasUnavailableReason, { label: () => string; body: () => string }> = {
  target_deleted: {
    label: () => m["admin_routing.badge.target_deleted"](),
    body: () => m["admin_routing.reason.target_deleted"](),
  },
  target_inactive: {
    label: () => m["admin_routing.badge.target_inactive"](),
    body: () => m["admin_routing.reason.target_inactive"](),
  },
  target_provider_inactive: {
    label: () => m["admin_routing.badge.target_provider_inactive"](),
    body: () => m["admin_routing.reason.target_provider_inactive"](),
  },
  target_is_alias: {
    label: () => m["admin_routing.badge.target_is_alias"](),
    body: () => m["admin_routing.reason.target_is_alias"](),
  },
};

/** The rules the gateway offers, as the picker lists them. The gateway
 *  validates the name, so a rule added there needs a line here and nothing
 *  else; one this table does not know renders as its own name. */
const RULES = ["first_available", "weighted", "cheapest"] as const;

const RULE_LABELS: Record<(typeof RULES)[number], () => string> = {
  first_available: () => m["admin_routing.rule.first_available"](),
  weighted: () => m["admin_routing.rule.weighted"](),
  cheapest: () => m["admin_routing.rule.cheapest"](),
};

/** How an upstream error is handled on an alias with more than one target. The
 *  gateway validates the name. */
export const ERROR_MODES = ["standard", "passthrough", "all"] as const;

export const ERROR_MODE_LABELS: Record<(typeof ERROR_MODES)[number], () => string> = {
  standard: () => m["admin_routing.errmode.standard"](),
  passthrough: () => m["admin_routing.errmode.passthrough"](),
  all: () => m["admin_routing.errmode.all"](),
};

/** What the chosen mode does: the one in force is explained, not all three at once. */
const ERROR_MODE_HINTS: Record<(typeof ERROR_MODES)[number], () => string> = {
  standard: () => m["admin_routing.errmode.standard_hint"](),
  passthrough: () => m["admin_routing.errmode.passthrough_hint"](),
  all: () => m["admin_routing.errmode.all_hint"](),
};

function errorModeHint(mode: string): string | undefined {
  return (ERROR_MODE_HINTS as Record<string, (() => string) | undefined>)[mode]?.();
}

/** A whole number within bounds, or empty when empty is allowed (inherit). */
function intIn(value: string, min: number, max: number, allowEmpty: boolean): boolean {
  if (value === "") return allowEmpty;
  return /^\d+$/.test(value) && Number(value) >= min && Number(value) <= max;
}

const optionalNumber = (value: string): number | null => (value === "" ? null : Number(value));

/**
 * The reason's words, or a generic pair for a code this console does not know
 * yet: a newer gateway may add one, and an unknown code must not take the
 * whole page down (a plain table lookup returned undefined and `.label()`
 * threw, leaving a blank screen).
 */
function reasonOf(code: string): { label: () => string; body: () => string } {
  return (
    (REASONS as Record<string, { label: () => string; body: () => string } | undefined>)[code] ?? {
      label: () => m["admin_routing.badge.unknown_reason"]({ code }),
      body: () => m["admin_routing.reason.unknown_reason"]({ code }),
    }
  );
}

const RULE_HINTS: Record<(typeof RULES)[number], () => string> = {
  first_available: () => m["admin_routing.rule.first_available_hint"](),
  weighted: () => m["admin_routing.rule.weighted_hint"](),
  cheapest: () => m["admin_routing.rule.cheapest_hint"](),
};

function ruleLabel(rule: string): string {
  return (RULE_LABELS as Record<string, (() => string) | undefined>)[rule]?.() ?? rule;
}

/** Whole minutes, which is how an administrator thinks about a session. */
function minutesOf(seconds: number): number {
  return Math.round(seconds / 60);
}

export function AdminRouting() {
  const aliases = useAliases();
  const create = useCreateAlias();
  const update = useUpdateAlias();
  const remove = useDeleteAlias();
  // The dialog's Public box saves at once. Held here, not in the dialog: a
  // failure has to be said even when the dialog is closed before the answer.
  const publish = useUpdateAlias();
  const toast = useOptionalToast();

  // The id, not the row: the dialog's access section saves at once, and has to
  // show what the refetched list says rather than what it said on opening.
  const [editingId, setEditingId] = useState<string | null>(null);
  const editing = aliases.data?.find((alias) => alias.id === editingId) ?? null;
  const [creating, setCreating] = useState(false);
  const [deleting, setDeleting] = useState<AdminAlias | null>(null);

  const columns: Column<AdminAlias>[] = [
    {
      key: "name",
      header: m["admin_routing.column.alias"](),
      render: (alias) => (
        <>
          <div>
            {alias.display_name || alias.name}{" "}
            {/* The kind is the target's, so it is read-only on the form. Shown
                here as a badge because "which surfaces serve this" is the first
                question about a name. */}
            <Badge>{alias.kind}</Badge>
          </div>
          {alias.display_name && alias.display_name !== alias.name && <div className={CODE}>{alias.name}</div>}
          {alias.description && <div className={MUTED}>{alias.description}</div>}
        </>
      ),
    },
    {
      key: "target",
      header: m["admin_routing.column.target"](),
      render: (alias) =>
        alias.targets.length === 0 ? (
          <span className={MUTED}>{m["admin_routing.form.target_none"]()}</span>
        ) : (
          <>
            {/* In the order the rule starts from. Each is a real link to the
                model, because "what is `fast` actually?" is the question this
                column exists to answer and it should be one click. */}
            <ol className="m-0 list-none p-0">
              {alias.targets.map((target) => (
                <li key={target.id} className="flex flex-wrap items-center gap-1">
                  <Link to={`/admin/models/${target.id}`}>{target.name}</Link>
                  {alias.route_rule === "weighted" ? (
                    <span className={MUTED}>
                      {m["admin_routing.row.weight"]({ weight: target.weight })}
                    </span>
                  ) : null}
                  {target.breaker_state === "open" ? (
                    <Badge tone="danger">{m["admin_routing.row.breaker_open"]()}</Badge>
                  ) : target.breaker_state === "probing" ? (
                    <Badge tone="danger">{m["admin_routing.row.breaker_probing"]()}</Badge>
                  ) : null}
                  {!target.available && target.unavailable_reason ? (
                    <Badge tone="danger">{reasonOf(target.unavailable_reason).label()}</Badge>
                  ) : null}
                </li>
              ))}
            </ol>
            {alias.targets.length > 1 ? (
              <div className={MUTED}>
                {ruleLabel(alias.route_rule)}
                {" · "}
                {alias.route_sticky_ttl_seconds > 0
                  ? m["admin_routing.row.sticky"]({
                      minutes: minutesOf(alias.route_sticky_ttl_seconds),
                    })
                  : m["admin_routing.row.not_sticky"]()}
                {alias.route_rule === "cheapest" &&
                (alias.route_price_input_weight !== 1 || alias.route_price_output_weight !== 1)
                  ? ` · ${m["admin_routing.row.price_weights"]({
                      input: alias.route_price_input_weight,
                      output: alias.route_price_output_weight,
                    })}`
                  : null}
              </div>
            ) : null}
          </>
        ),
    },
    {
      key: "access",
      header: m["admin_routing.column.access"](),
      render: (alias) =>
        !alias.is_public && alias.granted_to.length === 0 && alias.granted_to_users.length === 0 ? (
          <span className={MUTED}>{m["admin_routing.access.nobody"]()}</span>
        ) : (
          <div className={CHIPS}>
            {alias.is_public && <Badge>{m["admin_routing.badge.public"]()}</Badge>}
            {alias.granted_to.map((group) => (
              <Badge key={group}>{group}</Badge>
            ))}
            {alias.granted_to_users.map((user) => (
              <Badge key={user}>{user}</Badge>
            ))}
          </div>
        ),
    },
    {
      key: "status",
      header: m["admin_routing.column.status"](),
      render: (alias) => (
        <div className={CHIPS}>
          {alias.status === "available" ? (
            <Badge tone="ok">{m["admin_routing.badge.available"]()}</Badge>
          ) : (
            // The reason beside the state, never instead of it: "Unavailable"
            // on its own is not something an administrator can act on, which is
            // the whole point of ADR 0101's three named reasons.
            <Badge tone="danger">
              {m["admin_routing.badge.unavailable"]()}
              {alias.unavailable_reason
                ? `: ${reasonOf(alias.unavailable_reason).label()}`
                : ""}
            </Badge>
          )}
          {alias.is_active ? (
            <Badge tone="ok">{m["admin_routing.badge.active"]()}</Badge>
          ) : (
            <Badge>{m["admin_routing.badge.inactive"]()}</Badge>
          )}
        </div>
      ),
    },
    {
      key: "actions",
      header: "",
      render: (alias) => (
        <div className={ROW_ACTIONS}>
          <Button variant="secondary" onClick={() => {
              if (!publish.isPending) publish.reset();
              setEditingId(alias.id);
            }}>
            {m["admin_routing.action.edit"]()}
          </Button>
          <RowActions
            label={m["table.row_actions"]({ name: alias.name })}
            actions={[
              {
                key: "toggle",
                label: alias.is_active
                  ? m["admin_routing.action.deactivate"]()
                  : m["admin_routing.action.activate"](),
                onSelect: () =>
                  update.mutate(
                    { id: alias.id, is_active: !alias.is_active },
                    {
                      onSuccess: () =>
                        toast?.add({ title: m["admin_routing.toast.updated"](), type: "success" }),
                      onError: () =>
                        toast?.add({
                          title: m["admin_routing.toast.update_failed"](),
                          type: "error",
                        }),
                    },
                  ),
                disabled: update.isPending && update.variables?.id === alias.id,
              },
              {
                key: "delete",
                label: m["admin_routing.action.delete"](),
                onSelect: () => setDeleting(alias),
                destructive: true,
              },
            ]}
          />
        </div>
      ),
    },
  ];

  const rows = aliases.data ?? [];

  return (
    <div className={PAGE}>
      <PageHeader
        title={m["admin_routing.title"]()}
        subtitle={m["admin_routing.subtitle"]()}
        actions={
          <Button variant="primary" onClick={() => setCreating(true)}>
            {m["admin_routing.add_alias"]()}
          </Button>
        }
      />

      {/* The gateway's own sentences, verbatim. Every one of them names a fix
          an administrator can make, so rewriting them here would only lose
          information. */}
      {create.error ? (
        <Notice tone="danger" title={m["admin_routing.toast.create_failed"]()}>
          {/* i18n: server text — the API's own error message. */}
          {create.error instanceof Error ? create.error.message : m["admin_routing.unknown_error"]()}
        </Notice>
      ) : null}
      {update.error ? (
        <Notice tone="danger" title={m["admin_routing.toast.update_failed"]()}>
          {/* i18n: server text — the API's own error message. */}
          {update.error instanceof Error ? update.error.message : m["admin_routing.unknown_error"]()}
        </Notice>
      ) : null}
      {publish.error && !editing ? (
        <Notice tone="danger" title={m["admin_routing.toast.update_failed"]()}>
          {/* i18n: server text — the API's own error message. */}
          {publish.error.message}
        </Notice>
      ) : null}
      {remove.error ? (
        <Notice tone="danger" title={m["admin_routing.toast.delete_failed"]()}>
          {/* i18n: server text — the API's own error message. */}
          {remove.error instanceof Error ? remove.error.message : m["admin_routing.unknown_error"]()}
        </Notice>
      ) : null}

      {/* The three states, explained once here rather than as a tooltip on each
          badge: an unavailable alias still exists, still has its grants, and is
          still answering requests with a 503. */}
      {rows
        .filter((alias) => alias.status === "unavailable" && alias.unavailable_reason)
        .map((alias) => (
          <Notice key={alias.id} tone="danger" title={`${alias.name}: ${reasonOf(alias.unavailable_reason!).label()}`}>
            {reasonOf(alias.unavailable_reason!).body()}
          </Notice>
        ))}

      <FailoverDefaults />

      <Card flush>
        {aliases.isPending ? (
          <Spinner label={m["admin_routing.loading"]()} />
        ) : aliases.error ? (
          <Notice tone="danger" title={m["admin_routing.load_error.title"]()}>
            {/* i18n: server text — the API's own error message. */}
            {aliases.error instanceof Error
              ? aliases.error.message
              : m["admin_routing.unknown_error"]()}
          </Notice>
        ) : (
          <Table
            stack
            columns={columns}
            rows={rows}
            rowKey={(alias) => alias.id}
            empty={m["admin_routing.empty"]()}
            caption={m["admin_routing.caption"]()}
          />
        )}
      </Card>

      {creating || editing ? (
        <AliasDialog
          alias={editing}
          busy={create.isPending || update.isPending}
          publishing={publish.isPending}
          publishError={publish.variables?.id === editing?.id ? publish.error : null}
          onPublish={(id, isPublic) =>
            publish.mutate(
              { id, is_public: isPublic },
              {
                onSuccess: () =>
                  toast?.add({ title: m["admin_routing.toast.updated"](), type: "success" }),
                onError: () =>
                  toast?.add({ title: m["admin_routing.toast.update_failed"](), type: "error" }),
              },
            )
          }
          onClose={() => {
            setCreating(false);
            setEditingId(null);
          }}
          onSubmit={(body) => {
            if (editing) {
              update.mutate(
                { id: editing.id, ...body },
                {
                  onSuccess: () => {
                    toast?.add({
                      title: m["admin_routing.toast.updated"](),
                      type: "success",
                    });
                    setEditingId(null);
                  },
                  onError: () =>
                    toast?.add({
                      title: m["admin_routing.toast.update_failed"](),
                      type: "error",
                    }),
                },
              );
            } else {
              create.mutate(body, {
                onSuccess: () => {
                  toast?.add({ title: m["admin_routing.toast.created"](), type: "success" });
                  setCreating(false);
                },
                onError: () =>
                  toast?.add({
                    title: m["admin_routing.toast.create_failed"](),
                    type: "error",
                  }),
              });
            }
          }}
        />
      ) : null}

      <Dialog
        open={deleting !== null}
        onClose={() => setDeleting(null)}
        title={m["admin_routing.delete.title"]({ name: deleting?.name ?? "" })}
        footer={
          <>
            <Button onClick={() => setDeleting(null)}>{m["model_detail.delete.cancel"]()}</Button>
            <Button
              variant="danger"
              busy={remove.isPending}
              onClick={() =>
                deleting &&
                remove.mutate(deleting.id, {
                  onSuccess: () => {
                    toast?.add({ title: m["admin_routing.toast.deleted"](), type: "success" });
                    setDeleting(null);
                  },
                  onError: () =>
                    toast?.add({
                      title: m["admin_routing.toast.delete_failed"](),
                      type: "error",
                    }),
                })
              }
            >
              {m["admin_routing.delete.confirm"]()}
            </Button>
          </>
        }
      >
        <p>
          <Message
            message={m["admin_routing.delete.body"]}
            markup={{ code: (children) => <code className={CODE}>{children}</code> }}
            inputs={{ name: deleting?.name ?? "" }}
          />
        </p>
      </Dialog>
    </div>
  );
}

interface TargetRow {
  /** Stable across re-ordering, so React keeps each row's focus. */
  key: number;
  modelId: string;
  weight: string;
}

/**
 * Create and edit, as one form.
 *
 * The route is a list: each row picks a model and, under the weighted rule, a
 * share. Order is the operator's order (first available starts from the top; a
 * tie under the other rules falls back to it). The kind follows the first
 * target on create and is fixed on edit: the gateway refuses a route whose
 * targets serve different API surfaces (ADR 0101, "Designed for routing"), so
 * the pickers simply do not offer them — a control that could be set to
 * something the server would reject is worse than one that cannot be.
 */
function AliasDialog({
  alias,
  busy,
  publishing,
  publishError,
  onPublish,
  onClose,
  onSubmit,
}: {
  alias: AdminAlias | null;
  busy: boolean;
  publishing: boolean;
  publishError: Error | null;
  onPublish: (id: string, isPublic: boolean) => void;
  onClose: () => void;
  onSubmit: (body: {
    name: string;
    display_name: string | null;
    description: string | null;
    targets: { model_id: string; weight: number }[];
    route_rule: string;
    route_sticky_ttl_seconds?: number;
    route_price_input_weight: number;
    route_price_output_weight: number;
    route_error_mode: string | null;
    route_max_attempts: number | null;
    route_breaker_failures: number | null;
    route_breaker_cooldown_seconds: number | null;
    route_breaker_first_byte_seconds: number | null;
    is_public?: boolean;
  }) => void;
}) {
  // The catalogue, at the console's maximum page size: an administrator's
  // target is a model they know the name of, and a picker that cannot find it
  // is a picker that cannot be used.
  const models = useModels({ limit: 200 });

  const [name, setName] = useState(alias?.name ?? "");
  const [displayName, setDisplayName] = useState(alias?.display_name ?? "");
  const [description, setDescription] = useState(alias?.description ?? "");
  // Only for a new alias; an existing one reads and saves its own.
  const [isPublic, setIsPublic] = useState(false);
  const [rule, setRule] = useState<string>(alias?.route_rule ?? "first_available");
  // As the dialog opened: the alias is refetched under it, and Save sends the
  // window only if the administrator changed it.
  const [initialMinutes] = useState(() => minutesOf(alias?.route_sticky_ttl_seconds ?? 3600));
  const [minutes, setMinutes] = useState(String(initialMinutes));
  const [inputWeight, setInputWeight] = useState(String(alias?.route_price_input_weight ?? 1));
  const [outputWeight, setOutputWeight] = useState(String(alias?.route_price_output_weight ?? 1));
  const defaults = useRoutingSettings().data;
  const [errorMode, setErrorMode] = useState(alias?.route_error_mode ?? "");
  const [maxAttempts, setMaxAttempts] = useState(String(alias?.route_max_attempts ?? ""));
  const [breakerFailures, setBreakerFailures] = useState(
    String(alias?.route_breaker_failures ?? ""),
  );
  const [breakerCooldown, setBreakerCooldown] = useState(
    String(alias?.route_breaker_cooldown_seconds ?? ""),
  );
  const [breakerFirstByte, setBreakerFirstByte] = useState(
    String(alias?.route_breaker_first_byte_seconds ?? ""),
  );
  const [nextKey, setNextKey] = useState(1000);
  const [rows, setRows] = useState<TargetRow[]>(() =>
    alias && alias.targets.length > 0
      ? alias.targets.map((target, index) => ({
          key: index,
          modelId: target.id,
          weight: String(target.weight),
        }))
      : [{ key: 0, modelId: "", weight: "1" }],
  );

  const all = models.data?.items ?? [];
  const candidates = all.filter(
    (model) => model.kind !== "search" && model.provider_kind !== "internal" && model.is_active,
  );
  // An alias being edited may point at models this picker does not offer —
  // deactivated, internal, or a search tier — and dropping one from its row
  // would silently rewrite the target to whatever happens to be first.
  const current: AliasTarget[] = alias?.targets ?? [];

  const firstChosen = rows.find((row) => row.modelId !== "")?.modelId ?? "";
  const chosenKind: ModelKind | null =
    alias?.kind ??
    candidates.find((model) => model.id === firstChosen)?.kind ??
    null;
  const offered = chosenKind ? candidates.filter((model) => model.kind === chosenKind) : candidates;

  const setRow = (key: number, change: Partial<TargetRow>) =>
    setRows((list) => list.map((row) => (row.key === key ? { ...row, ...change } : row)));
  const move = (index: number, by: -1 | 1) =>
    setRows((list) => {
      const to = index + by;
      if (to < 0 || to >= list.length) return list;
      const copy = [...list];
      [copy[index], copy[to]] = [copy[to]!, copy[index]!];
      return copy;
    });

  const chosen = rows.filter((row) => row.modelId !== "");
  const weightsValid = chosen.every((row) => {
    const weight = Number(row.weight);
    return Number.isInteger(weight) && weight >= 1 && weight <= 1000;
  });
  const minutesValid = /^\d+$/.test(minutes) && Number(minutes) <= 43200;
  const priceWeightValid = (value: string) =>
    /^\d+$/.test(value) && Number(value) >= 1 && Number(value) <= 1000;
  const priceWeightsValid = priceWeightValid(inputWeight) && priceWeightValid(outputWeight);

  const failoverValid =
    intIn(maxAttempts, 1, 8, true) &&
    intIn(breakerFailures, 1, 100, true) &&
    intIn(breakerCooldown, 1, 86400, true) &&
    intIn(breakerFirstByte, 1, 3600, true);

  const submit = () => {
    onSubmit({
      name: name.trim(),
      display_name: displayName.trim() || null,
      description: description.trim() || null,
      targets: chosen.map((row) => ({ model_id: row.modelId, weight: Number(row.weight) })),
      route_rule: rule,
      // Only when the administrator changed it, so opening and saving an alias
      // whose window is not a whole number of minutes does not round it.
      ...(Number(minutes) !== initialMinutes || alias === null
        ? { route_sticky_ttl_seconds: Number(minutes) * 60 }
        : {}),
      route_price_input_weight: Number(inputWeight),
      route_price_output_weight: Number(outputWeight),
      route_error_mode: errorMode === "" ? null : errorMode,
      route_max_attempts: optionalNumber(maxAttempts),
      route_breaker_failures: optionalNumber(breakerFailures),
      route_breaker_cooldown_seconds: optionalNumber(breakerCooldown),
      route_breaker_first_byte_seconds: optionalNumber(breakerFirstByte),
      // Only a new alias: an existing one saves Public on its own, and sending
      // it again here could undo a change made since.
      ...(alias === null ? { is_public: isPublic } : {}),
    });
  };

  const known = (RULES as readonly string[]).includes(rule);

  return (
    <Dialog
      open
      onClose={onClose}
      title={alias ? m["admin_routing.dialog.edit"]({ name: alias.name }) : m["admin_routing.dialog.new"]()}
      footer={
        <>
          <Button onClick={onClose}>{m["model_detail.delete.cancel"]()}</Button>
          <Button
            variant="primary"
            busy={busy}
            disabled={name.trim() === "" || chosen.length === 0 || !weightsValid || !minutesValid || !priceWeightsValid || !failoverValid}
            onClick={submit}
          >
            {alias ? m["admin_routing.action.save"]() : m["admin_routing.action.create"]()}
          </Button>
        </>
      }
    >
      <div className={FORM}>
        <Input
          label={m["admin_routing.form.name"]()}
          value={name}
          onChange={(event) => setName(event.target.value)}
          hint={<Message message={m["admin_routing.form.name_hint"]} markup={{ code: (c) => <code className={CODE}>{c}</code> }} />}
        />
        <Input
          label={m["admin_routing.form.display_name"]()}
          value={displayName}
          onChange={(event) => setDisplayName(event.target.value)}
          hint={m["admin_routing.form.display_name_hint"]()}
        />
        <Input
          label={m["admin_routing.form.description"]()}
          value={description}
          onChange={(event) => setDescription(event.target.value)}
        />

        <FieldGroup label={m["admin_routing.form.targets"]()} hint={m["admin_routing.form.targets_hint"]()}>
          {rows.map((row, index) => {
            // The row's current model stays selectable even when it is not a
            // candidate today (see `current`), and nothing another row already
            // picked is offered twice: the gateway refuses a duplicate.
            const orphan = current.find(
              (target) => target.id === row.modelId && !candidates.some((c) => c.id === target.id),
            );
            return (
              <div key={row.key} className="flex flex-wrap items-end gap-3">
                <div className="min-w-48 flex-1">
                <Select
                  label={m["admin_routing.form.target_n"]({ n: index + 1 })}
                  value={row.modelId}
                  onChange={(event) => setRow(row.key, { modelId: event.target.value })}
                >
                  <option value="">{m["admin_routing.form.target_none"]()}</option>
                  {orphan ? (
                    <option value={orphan.id}>
                      {orphan.name} ({m["admin_routing.badge.target_inactive"]()})
                    </option>
                  ) : null}
                  {offered
                    .filter(
                      (model) =>
                        model.id === row.modelId ||
                        !rows.some((other) => other.key !== row.key && other.modelId === model.id),
                    )
                    .map((model) => (
                      <option key={model.id} value={model.id}>
                        {model.display_name ? `${model.display_name} (${model.name})` : model.name}
                      </option>
                    ))}
                </Select>
                </div>
                {rule === "weighted" ? (
                  <div className="w-24">
                  <Input
                    label={m["admin_routing.form.weight_n"]({ n: index + 1 })}
                    type="number"
                    min={1}
                    max={1000}
                    value={row.weight}
                    onChange={(event) => setRow(row.key, { weight: event.target.value })}
                  />
                  </div>
                ) : null}
                <div className={`${ROW_ACTIONS} ${BESIDE_FIELD}`}>
                  <Button
                    variant="ghost"
                    disabled={index === 0}
                    aria-label={m["admin_routing.form.move_up"]({ n: index + 1 })}
                    onClick={() => move(index, -1)}
                  >
                    ↑
                  </Button>
                  <Button
                    variant="ghost"
                    disabled={index === rows.length - 1}
                    aria-label={m["admin_routing.form.move_down"]({ n: index + 1 })}
                    onClick={() => move(index, 1)}
                  >
                    ↓
                  </Button>
                  <Button
                    variant="ghost"
                    disabled={rows.length === 1}
                    aria-label={m["admin_routing.form.remove_target"]({ n: index + 1 })}
                    onClick={() => setRows((list) => list.filter((r) => r.key !== row.key))}
                  >
                    ✕
                  </Button>
                </div>
              </div>
            );
          })}
          <div>
            <Button
              onClick={() => {
                setRows((list) => [...list, { key: nextKey, modelId: "", weight: "1" }]);
                setNextKey((key) => key + 1);
              }}
            >
              {m["admin_routing.form.add_target"]()}
            </Button>
          </div>
        </FieldGroup>

          <Select
            label={m["admin_routing.form.rule"]()}
            value={rule}
            onChange={(event) => setRule(event.target.value)}
            hint={known ? RULE_HINTS[rule as (typeof RULES)[number]]() : undefined}
          >
            {/* A rule this console does not know, kept selectable so opening
                and saving an alias does not rewrite it to the default. */}
            {known ? null : <option value={rule}>{rule}</option>}
            {RULES.map((value) => (
              <option key={value} value={value}>
                {RULE_LABELS[value]()}
              </option>
            ))}
          </Select>

        {/* Only the cheapest rule reads them; hidden otherwise rather than
            shown disabled, because they mean nothing to the other rules. */}
        {rule === "cheapest" ? (
          <div className={FORM_ROW}>
            <Input
              label={m["admin_routing.form.price_input_weight"]()}
              type="number"
              min={1}
              max={1000}
              value={inputWeight}
              onChange={(event) => setInputWeight(event.target.value)}
              hint={m["admin_routing.form.price_weight_hint"]()}
            />
            <Input
              label={m["admin_routing.form.price_output_weight"]()}
              type="number"
              min={1}
              max={1000}
              value={outputWeight}
              onChange={(event) => setOutputWeight(event.target.value)}
            />
          </div>
        ) : null}

        <Input
          label={m["admin_routing.form.sticky"]()}
          type="number"
          min={0}
          max={43200}
          value={minutes}
          onChange={(event) => setMinutes(event.target.value)}
          hint={m["admin_routing.form.sticky_hint"]()}
        />

        {/* Overrides of the deployment defaults; empty inherits. Under More
            because most aliases never need one, opened when one is set. */}
        <Disclosure
          summary={m["admin_routing.form.failover"]()}
          defaultOpen={
            errorMode !== "" ||
            maxAttempts !== "" ||
            breakerFailures !== "" ||
            breakerCooldown !== "" ||
            breakerFirstByte !== ""
          }
        >
          <div className={FORM}>
            <Select
              label={m["admin_routing.errmode.label"]()}
              value={errorMode}
              onChange={(event) => setErrorMode(event.target.value)}
              hint={errorModeHint(errorMode || defaults?.error_mode || "standard")}
            >
              <option value="">{m["admin_routing.errmode.inherit"]()}</option>
              {ERROR_MODES.map((value) => (
                <option key={value} value={value}>
                  {ERROR_MODE_LABELS[value]()}
                </option>
              ))}
            </Select>
            <div className={FORM_ROW}>
              <Input
                label={m["admin_routing.attempts.label"]()}
                type="number"
                min={1}
                max={8}
                value={maxAttempts}
                onChange={(event) => setMaxAttempts(event.target.value)}
                hint={m["admin_routing.override.inherit_hint"]({ value: defaults?.max_attempts ?? 3 })}
              />
              <Input
                label={m["admin_routing.breaker.failures"]()}
                type="number"
                min={1}
                max={100}
                value={breakerFailures}
                onChange={(event) => setBreakerFailures(event.target.value)}
                hint={m["admin_routing.override.inherit_hint"]({ value: defaults?.breaker_failures ?? 3 })}
              />
            </div>
            <div className={FORM_ROW}>
              <Input
                label={m["admin_routing.breaker.cooldown"]()}
                type="number"
                min={1}
                max={86400}
                value={breakerCooldown}
                onChange={(event) => setBreakerCooldown(event.target.value)}
                hint={m["admin_routing.override.inherit_hint"]({ value: defaults?.breaker_cooldown_seconds ?? 30 })}
              />
              <Input
                label={m["admin_routing.breaker.first_byte"]()}
                type="number"
                min={1}
                max={3600}
                value={breakerFirstByte}
                onChange={(event) => setBreakerFirstByte(event.target.value)}
                hint={m["admin_routing.override.inherit_hint"]({ value: defaults?.breaker_first_byte_seconds ?? 300 })}
              />
            </div>
          </div>
        </Disclosure>

        {/* Read-only on purpose, and said to be: it is the targets' kind, and
            the server refuses a route that would mix them. Showing it as a
            disabled control with the reason next to it is what turns "why can't
            I pick the embedding model?" from a support ticket into a sentence
            on the screen. */}
        {chosenKind ? (
          <Input
            label={m["admin_routing.form.kind"]()}
            value={chosenKind}
            readOnly
            disabled
            hint={m["admin_routing.form.kind_hint"]()}
          />
        ) : null}

      {/* The same visibility controls the model page has, by id. Not reimplemented
          here for the reason that matters: an alias is a `models` row, so the
          grant endpoints take its id unchanged and there is nothing alias-shaped
          about granting access to one. */}
      <ModelAccess
        id={alias?.id ?? null}
        name={alias?.name ?? ""}
        grantedToUsers={alias?.granted_to_users ?? []}
        isPublic={alias ? alias.is_public : isPublic}
        publicBusy={publishing}
        publicError={publishError}
        onPublicChange={(next) => {
          // An alias that exists saves at once, like its grants; a new one
          // takes the box with it when it is created.
          if (!alias) {
            setIsPublic(next);
            return;
          }
          onPublish(alias.id, next);
        }}
      />

      {candidates.length === 0 && !alias ? (
        <Notice tone="warn">{m["admin_routing.form.no_targets"]()}</Notice>
      ) : null}
      </div>
    </Dialog>
  );
}

/**
 * The deployment-wide defaults an alias inherits: how it treats an upstream
 * error, how many targets a request tries, and the circuit breaker's numbers.
 * Applied by every gateway worker within ten seconds.
 */
function FailoverDefaults() {
  const settings = useRoutingSettings();
  const update = useUpdateRoutingSettings();
  const toast = useOptionalToast();
  const [draft, setDraft] = useState<Record<keyof RoutingSettings, string> | null>(null);

  const saved = settings.data;
  if (!saved) return null;
  const form =
    draft ??
    ({
      error_mode: saved.error_mode,
      max_attempts: String(saved.max_attempts),
      breaker_failures: String(saved.breaker_failures),
      breaker_cooldown_seconds: String(saved.breaker_cooldown_seconds),
      breaker_first_byte_seconds: String(saved.breaker_first_byte_seconds),
    } satisfies Record<keyof RoutingSettings, string>);
  const set = (key: keyof RoutingSettings, value: string) => setDraft({ ...form, [key]: value });
  const valid =
    intIn(form.max_attempts, 1, 8, false) &&
    intIn(form.breaker_failures, 1, 100, false) &&
    intIn(form.breaker_cooldown_seconds, 1, 86400, false) &&
    intIn(form.breaker_first_byte_seconds, 1, 3600, false);

  return (
    <Card title={m["admin_routing.defaults.title"]()} description={m["admin_routing.defaults.subtitle"]()}>
      <div className={FORM}>
        <Select
          label={m["admin_routing.errmode.label"]()}
          value={form.error_mode}
          onChange={(event) => set("error_mode", event.target.value)}
          hint={errorModeHint(form.error_mode)}
        >
          {ERROR_MODES.map((value) => (
            <option key={value} value={value}>
              {ERROR_MODE_LABELS[value]()}
            </option>
          ))}
        </Select>
        <div className={FORM_ROW}>
          <Input
            label={m["admin_routing.attempts.label"]()}
            type="number"
            min={1}
            max={8}
            value={form.max_attempts}
            onChange={(event) => set("max_attempts", event.target.value)}
          />
          <Input
            label={m["admin_routing.breaker.failures"]()}
            type="number"
            min={1}
            max={100}
            value={form.breaker_failures}
            onChange={(event) => set("breaker_failures", event.target.value)}
          />
        </div>
        <div className={FORM_ROW}>
          <Input
            label={m["admin_routing.breaker.cooldown"]()}
            type="number"
            min={1}
            max={86400}
            value={form.breaker_cooldown_seconds}
            onChange={(event) => set("breaker_cooldown_seconds", event.target.value)}
          />
          <Input
            label={m["admin_routing.breaker.first_byte"]()}
            type="number"
            min={1}
            max={3600}
            value={form.breaker_first_byte_seconds}
            onChange={(event) => set("breaker_first_byte_seconds", event.target.value)}
          />
        </div>
        <div>
          <Button
            variant="primary"
            busy={update.isPending}
            disabled={draft === null || !valid}
            onClick={() =>
              update.mutate(
                {
                  error_mode: form.error_mode,
                  max_attempts: Number(form.max_attempts),
                  breaker_failures: Number(form.breaker_failures),
                  breaker_cooldown_seconds: Number(form.breaker_cooldown_seconds),
                  breaker_first_byte_seconds: Number(form.breaker_first_byte_seconds),
                },
                {
                  onSuccess: () => {
                    setDraft(null);
                    toast?.add({ title: m["admin_routing.defaults.saved"](), type: "success" });
                  },
                  onError: () =>
                    toast?.add({ title: m["admin_routing.defaults.save_failed"](), type: "error" }),
                },
              )
            }
          >
            {m["admin_routing.defaults.save"]()}
          </Button>
        </div>
      </div>
    </Card>
  );
}
