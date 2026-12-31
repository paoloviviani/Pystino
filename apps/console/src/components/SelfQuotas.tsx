import { Badge, Button, Dialog, Input, Notice, Select, Spinner } from "@llmp/ui";
import { useState } from "react";
import {
  type CreateMyLimitInput,
  useCreateMyLimit,
  useDeleteMyLimit,
  useKeyLimits,
  useMyLimitProviders,
  useUpdateMyLimit,
} from "../lib/queries";
import { FORM } from "../lib/layout";
import { quotaFilter } from "../lib/quota-filter";
import type { ApiKey } from "../lib/types";
import { useOptionalToast } from "../lib/toast";
import { m } from "../paraglide/messages.js";

/**
 * Quotas a user sets on themselves or on one of their own keys (ADR 0148).
 *
 * They add to the administrators' rules, so they can only tighten. The server
 * decides everything; this only offers the form and the two actions a user has
 * on a rule of their own, changing its limit and deleting it.
 */

const WINDOWS: { value: string; label: () => string }[] = [
  { value: "w:3600", label: m["selfquota.window.hour"] },
  { value: "w:86400", label: m["selfquota.window.day_rolling"] },
  { value: "w:604800", label: m["selfquota.window.week_rolling"] },
  { value: "p:day", label: m["selfquota.window.day"] },
  { value: "p:week", label: m["selfquota.window.week"] },
  { value: "p:month", label: m["selfquota.window.month"] },
  { value: "p:quarter", label: m["selfquota.window.quarter"] },
  { value: "p:year", label: m["selfquota.window.year"] },
];

const METRICS: { value: CreateMyLimitInput["metric"]; label: () => string }[] = [
  { value: "cost", label: m["selfquota.metric.cost"] },
  { value: "requests", label: m["selfquota.metric.requests"] },
  { value: "tokens", label: m["selfquota.metric.tokens"] },
  { value: "own_search_requests", label: m["selfquota.metric.searches"] },
];

function errorText(error: unknown): string {
  // i18n: server text — the API's own error message.
  return error instanceof Error ? error.message : m["selfquota.unknown_error"]();
}

export function AddQuotaDialog({
  open,
  apiKey,
  onClose,
}: {
  open: boolean;
  /** Set to limit one key; left out to limit the user. */
  apiKey?: ApiKey | null;
  onClose: () => void;
}) {
  const create = useCreateMyLimit();
  const toast = useOptionalToast();
  const [name, setName] = useState("");
  const [metric, setMetric] = useState<CreateMyLimitInput["metric"]>("cost");
  const [window, setWindow] = useState("p:month");
  const [model, setModel] = useState("");
  const [provider, setProvider] = useState("");
  const providers = useMyLimitProviders(open);
  const filtered = metric !== "own_search_requests";
  const [value, setValue] = useState("");

  const close = () => {
    setName("");
    setModel("");
    setProvider("");
    setValue("");
    create.reset();
    onClose();
  };

  const submit = () => {
    const [kind, amount] = window.split(":");
    create.mutate(
      {
        name: name.trim(),
        api_key_id: apiKey?.id ?? null,
        model_name: !filtered || model.trim() === "" ? null : model.trim(),
        provider_id: !filtered || provider === "" ? null : provider,
        metric,
        window_seconds: kind === "w" ? Number(amount) : null,
        period: kind === "p" ? (amount as CreateMyLimitInput["period"]) : null,
        limit_value: value.trim(),
      },
      {
        onSuccess: () => {
          toast?.add({ title: m["selfquota.toast_added"](), type: "success" });
          close();
        },
      },
    );
  };

  return (
    <Dialog
      open={open}
      title={
        apiKey
          ? m["selfquota.add_key_title"]({ name: apiKey.name || apiKey.prefix })
          : m["selfquota.add_title"]()
      }
      onClose={close}
      footer={
        <>
          <Button onClick={close}>{m["selfquota.cancel"]()}</Button>
          <Button
            variant="primary"
            busy={create.isPending}
            disabled={value.trim() === "" || Number.isNaN(Number(value))}
            onClick={submit}
          >
            {m["selfquota.add"]()}
          </Button>
        </>
      }
    >
      <div className={FORM}>
      <p>{apiKey ? m["selfquota.add_key_intro"]() : m["selfquota.add_intro"]()}</p>
      {create.error ? <Notice tone="danger">{errorText(create.error)}</Notice> : null}
      <Input
        label={m["selfquota.name"]()}
        value={name}
        onChange={(event) => setName(event.target.value)}
      />
      <Select
        label={m["selfquota.metric"]()}
        value={metric}
        onChange={(event) => setMetric(event.target.value as CreateMyLimitInput["metric"])}
        hint={metric === "own_search_requests" ? m["selfquota.metric.searches_hint"]() : undefined}
      >
        {METRICS.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label()}
          </option>
        ))}
      </Select>
      <Select
        label={m["selfquota.window"]()}
        value={window}
        onChange={(event) => setWindow(event.target.value)}
        hint={m["selfquota.window_hint"]()}
      >
        {WINDOWS.map((option) => (
          <option key={option.value} value={option.value}>
            {option.label()}
          </option>
        ))}
      </Select>
      <Input
        label={m["selfquota.limit"]()}
        value={value}
        inputMode="decimal"
        onChange={(event) => setValue(event.target.value)}
        hint={metric === "cost" ? m["selfquota.limit_hint_cost"]() : undefined}
      />
      {filtered ? (
        <>
          <Select
            label={m["selfquota.provider"]()}
            value={provider}
            onChange={(event) => setProvider(event.target.value)}
            hint={providers.error ? errorText(providers.error) : m["selfquota.provider_hint"]()}
          >
            <option value="">{m["selfquota.provider_any"]()}</option>
            {providers.data?.items.map((option) => (
              <option key={option.id} value={option.id}>
                {option.byok ? m["selfquota.provider_own"]({ name: option.name }) : option.name}
              </option>
            ))}
          </Select>
          <Input
            label={m["selfquota.model"]()}
            value={model}
            onChange={(event) => setModel(event.target.value)}
            hint={m["selfquota.model_hint"]()}
          />
        </>
      ) : null}
      </div>
    </Dialog>
  );
}

/** Change the limit of, or delete, a quota the user set. */
export function OwnQuotaActions({ ruleId, name }: { ruleId: string; name: string }) {
  const update = useUpdateMyLimit();
  const remove = useDeleteMyLimit();
  const toast = useOptionalToast();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState("");
  const [confirming, setConfirming] = useState(false);

  return (
    <>
      <div className="flex gap-2">
        <Button variant="ghost" onClick={() => setEditing(true)}>
          {m["selfquota.change"]()}
        </Button>
        <Button variant="ghost" className="text-danger" onClick={() => setConfirming(true)}>
          {m["selfquota.delete"]()}
        </Button>
      </div>
      <Dialog
        open={editing}
        title={m["selfquota.change_title"]({ name })}
        onClose={() => setEditing(false)}
        footer={
          <>
            <Button onClick={() => setEditing(false)}>{m["selfquota.cancel"]()}</Button>
            <Button
              variant="primary"
              busy={update.isPending}
              disabled={value.trim() === "" || Number.isNaN(Number(value))}
              onClick={() =>
                update.mutate(
                  { ruleId, limit_value: value.trim() },
                  {
                    onSuccess: () => {
                      toast?.add({ title: m["selfquota.toast_changed"](), type: "success" });
                      setEditing(false);
                      setValue("");
                    },
                  },
                )
              }
            >
              {m["selfquota.save"]()}
            </Button>
          </>
        }
      >
        {update.error ? <Notice tone="danger">{errorText(update.error)}</Notice> : null}
        <Input
          label={m["selfquota.limit"]()}
          value={value}
          inputMode="decimal"
          onChange={(event) => setValue(event.target.value)}
        />
      </Dialog>
      <Dialog
        open={confirming}
        title={m["selfquota.delete_title"]({ name })}
        onClose={() => setConfirming(false)}
        footer={
          <>
            <Button onClick={() => setConfirming(false)}>{m["selfquota.cancel"]()}</Button>
            <Button
              variant="danger"
              busy={remove.isPending}
              onClick={() =>
                remove.mutate(ruleId, {
                  onSuccess: () => {
                    toast?.add({ title: m["selfquota.toast_deleted"](), type: "success" });
                    setConfirming(false);
                  },
                })
              }
            >
              {m["selfquota.delete_confirm"]()}
            </Button>
          </>
        }
      >
        {remove.error ? <Notice tone="danger">{errorText(remove.error)}</Notice> : null}
        <p>{m["selfquota.delete_body"]()}</p>
      </Dialog>
    </>
  );
}

/** The quotas on one key: the administrators' and the user's own. */
export function KeyLimitsDialog({
  apiKey,
  onClose,
}: {
  apiKey: ApiKey | null;
  onClose: () => void;
}) {
  const limits = useKeyLimits(apiKey?.id ?? null);
  const [adding, setAdding] = useState(false);
  const rules = limits.data?.items ?? [];

  return (
    <>
      <Dialog
        open={apiKey !== null}
        title={m["selfquota.key_title"]({ name: apiKey?.name || apiKey?.prefix || "" })}
        onClose={onClose}
        footer={
          <>
            <Button onClick={onClose}>{m["selfquota.close"]()}</Button>
            <Button variant="primary" onClick={() => setAdding(true)}>
              {m["selfquota.add_key_button"]()}
            </Button>
          </>
        }
      >
        {limits.isPending ? <Spinner /> : null}
        {limits.error ? <Notice tone="danger">{errorText(limits.error)}</Notice> : null}
        {limits.data && rules.length === 0 ? <p>{m["selfquota.key_none"]()}</p> : null}
        <ul className="m-0 flex list-none flex-col gap-3 p-0 text-control">
          {rules.map((rule) => (
            <li key={rule.id} className="flex items-center justify-between gap-3">
              <div className="flex flex-col gap-1">
                <span>
                  {rule.name || m["selfquota.unnamed"]()} ·{" "}
                  {m["selfquota.rule_line"]({
                    metric: rule.metric,
                    limit: rule.limit_value,
                    window: rule.window_label,
                  })}
                </span>
                <span className="flex gap-1">
                  <Badge>
                    {rule.self_imposed ? m["selfquota.badge_own"]() : m["selfquota.badge_admin"]()}
                  </Badge>
                  {quotaFilter(rule) ? <Badge>{quotaFilter(rule)}</Badge> : null}
                </span>
              </div>
              {rule.self_imposed ? <OwnQuotaActions ruleId={rule.id} name={rule.name} /> : null}
            </li>
          ))}
        </ul>
      </Dialog>
      <AddQuotaDialog open={adding} apiKey={apiKey} onClose={() => setAdding(false)} />
    </>
  );
}
