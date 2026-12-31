import { Badge, Button, Card, Input, Meter, Money, Notice, Spinner } from "@llmp/ui";
import { formatMoney, useExactMoney } from "@llmp/ui";
import { useState } from "react";
import { PageHeader } from "../components/PageHeader";
import { AddQuotaDialog, OwnQuotaActions } from "../components/SelfQuotas";
import { formatNumber } from "../lib/format";
import { PAGE, QUOTA, QUOTA_DETAIL, QUOTA_HEAD, QUOTA_LIST, QUOTA_NAME } from "../lib/layout";
import { unitFor } from "../lib/metrics";
import { recentPeriods } from "../lib/periods";
import { useMyLimits, useMyReport, useSetNotificationThresholds } from "../lib/queries";
import { quotaFilter } from "../lib/quota-filter";
import { spentAndReserved } from "../lib/quota-reserved";
import { useOptionalToast } from "../lib/toast";
import type { MyLimit } from "../lib/types";
import { m } from "../paraglide/messages.js";

/**
 * Where this user stands against every ceiling that applies to them, and the
 * page the console opens on: "how much is left" is the question to answer first.
 *
 * Quotas are *all rules must pass* (ADR 0009), so this is a list of ceilings
 * and the binding one is whichever is nearest. Nothing here computes that:
 * "nearest" across euros, tokens and requests is not a comparison that can be
 * made honestly, and a single headline number that quietly picked one metric
 * would be worse than three honest bars.
 */
export function Quotas() {
  // Only the billing currency, for the meters. The figures themselves are on
  // "Your usage".
  const currency = useMyReport(recentPeriods()[0]?.value ?? "", "total").data?.currency ?? "EUR";
  const limits = useMyLimits();
  const [adding, setAdding] = useState(false);
  const loaded = !limits.error && !limits.isPending;
  const rules = limits.data?.items ?? [];

  return (
    <div className={PAGE}>
      <PageHeader
        title={m["quotas.title"]()}
        subtitle={m["overview.quotas.description"]()}
        actions={
          loaded && <Button onClick={() => setAdding(true)}>{m["overview.quotas.add"]()}</Button>
        }
      />
      <AddQuotaDialog open={adding} onClose={() => setAdding(false)} />

      {limits.error ? (
        <Notice tone="danger" title={m["overview.quotas.load_error.title"]()}>
          {/* i18n: server text — the API's own error message. */}
          {limits.error instanceof Error ? limits.error.message : m["overview.unknown_error"]()}
        </Notice>
      ) : limits.isPending ? (
        <Card>
          <Spinner label={m["overview.quotas.loading"]()} />
        </Card>
      ) : (
        <Card>
          {rules.length === 0 ? (
            // Said plainly rather than left blank: an empty card reads as a
            // screen that failed to load, and "no limit" is worth stating.
            <p className="text-body text-ink-muted">{m["overview.quotas.none"]()}</p>
          ) : (
            <div className={QUOTA_LIST}>
              {rules.map((rule) => (
                <QuotaMeter key={rule.id} rule={rule} currency={currency} />
              ))}
            </div>
          )}
        </Card>
      )}
    </div>
  );
}

function QuotaMeter({ rule, currency }: { rule: MyLimit; currency: string }) {
  const limit = Number(rule.limit_value);
  // Absent is not zero. An unreachable counter store must not draw as an
  // untouched budget, so no bar is drawn at all rather than a guessed one.
  const figures =
    rule.current_value == null ? null : spentAndReserved(rule.current_value, rule.reserved);
  const used = figures === null ? null : figures.spent;
  const exact = useExactMoney();
  const thresholds = useSetNotificationThresholds();
  const toast = useOptionalToast();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(
    (rule.notification_thresholds ?? []).join(", "),
  );

  return (
    <div className={QUOTA}>
      <div className={QUOTA_HEAD}>
        <span className={QUOTA_NAME}>{rule.name}</span>
        {/* "Yours" already says whose a rule you set is. */}
        {!rule.self_imposed && <Badge>{SCOPE_LABEL[rule.scope]?.() ?? rule.scope}</Badge>}
        {quotaFilter(rule) && <Badge>{quotaFilter(rule)}</Badge>}
        {rule.self_imposed && <Badge>{m["overview.quotas.own_badge"]()}</Badge>}
        {rule.self_imposed && <OwnQuotaActions ruleId={rule.id} name={rule.name} />}
      </div>
      {used === null ? (
        <p className={QUOTA_DETAIL}>{m["overview.quotas.unavailable"]()}</p>
      ) : (
        <>
          <Meter
            value={used}
            reserved={figures?.reserved}
            reservedLabel={
              figures && figures.reserved > 0
                ? m["quota.reserved_legend"]({
                    amount:
                      rule.metric === "cost"
                        ? formatMoney(figures.reservedText, currency, { exact })
                        : formatNumber(figures.reserved),
                  })
                : undefined
            }
            limit={limit}
            label={m["overview.quotas.meter_label"]({ name: rule.name, window: rule.window_label })}
          />
          <p className={QUOTA_DETAIL}>
            {rule.metric === "cost" ? (
              <>
                <Money amount={figures?.spentText ?? "0"} currency={currency} />{" "}
                {m["overview.quotas.cost_of"]()}{" "}
                <Money amount={rule.limit_value} currency={currency} />
              </>
            ) : (
              m["overview.quotas.count_line"]({
                used,
                limit,
                unit: unitFor(rule.metric),
              })
            )}{" "}
            · {rule.window_label}
          </p>
          {editing ? (
            <form
              className="flex items-end gap-2"
              onSubmit={(event) => {
                event.preventDefault();
                thresholds.mutate(
                  {
                    ruleId: rule.id,
                    thresholds: value
                      .split(",")
                      .map((part) => Number(part.trim()))
                      .filter((n) => Number.isInteger(n) && n >= 1 && n <= 100),
                  },
                  {
                    onSuccess: () => {
                      toast?.add({ title: m["overview.quotas.notices_saved"](), type: "success" });
                      setEditing(false);
                    },
                    onError: () =>
                      toast?.add({
                        title: m["overview.quotas.notices_failed"](),
                        type: "error",
                      }),
                  },
                );
              }}
            >
              <div className="w-40">
                <Input
                  label={m["overview.quotas.thresholds_aria"]({ name: rule.name })}
                  hideLabel
                  value={value}
                  onChange={(event) => setValue(event.target.value)}
                  placeholder={m["overview.quotas.thresholds_placeholder"]()}
                  autoFocus
                />
              </div>
              <Button variant="ghost" onClick={() => setEditing(false)}>
                {m["overview.quotas.cancel"]()}
              </Button>
              <Button type="submit" busy={thresholds.isPending}>
                {m["overview.quotas.save"]()}
              </Button>
            </form>
          ) : (
            <button
              type="button"
              onClick={() => setEditing(true)}
              className="cursor-pointer text-left text-small text-ink-faint underline-offset-2 hover:text-ink-muted hover:underline"
            >
              {(rule.notification_thresholds ?? []).length > 0
                ? m["overview.quotas.threshold_set"]({
                    thresholds: (rule.notification_thresholds ?? []).join("%, "),
                  })
                : m["overview.quotas.threshold_unset"]()}
            </button>
          )}
        </>
      )}
    </div>
  );
}

const SCOPE_LABEL: Record<string, () => string> = {
  global: m["overview.quotas.scope.global"],
  group: m["overview.quotas.scope.group"],
  user: m["overview.quotas.scope.user"],
};
