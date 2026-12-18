import type { AdminProvider, LimitRule, QuotaWindowHealth } from "./types";
import { exhausted, nearLimit } from "./quota-state";

/** One thing on the Summary page: what is wrong, and where it is fixed. */
export interface AttentionItem {
  /** Stable, language-independent: keys and test hooks. */
  id: string;
  /** `danger` is something refusing or exposing now; `warn` is a thing to do. */
  tone: "danger" | "warn";
  count?: number;
  to: string;
}

export interface AttentionInput {
  /** `undefined` while a source is still loading or could not be read: an item
   * is raised only from a fact, never from the absence of one. */
  privacyEnabled?: boolean;
  identityProviderCount?: number;
  providers?: Pick<AdminProvider, "is_active" | "unpriced_model_count" | "out_of_credit_at">[];
  modelsNeedingPrice?: number;
  rules?: LimitRule[];
  health?: Pick<QuotaWindowHealth, "difference" | "is_active">[];
  awaitingApproval?: number;
}

const ZERO = /^-?0+(\.0+)?$/;

/**
 * The open items across the administration screens, most urgent first.
 *
 * Each one is already visible on the screen that fixes it (a banner, a badge, a
 * status column); this gathers them so the first page an administrator opens
 * says whether there is anything to do, instead of repeating the sidebar.
 */
export function attentionItems(input: AttentionInput): AttentionItem[] {
  const items: AttentionItem[] = [];
  const add = (item: AttentionItem) => {
    if (item.count === undefined || item.count > 0) items.push(item);
  };

  if (input.privacyEnabled === false) {
    items.push({ id: "privacy_off", tone: "danger", to: "/admin/privacy" });
  }
  if (input.identityProviderCount === 0) {
    items.push({ id: "no_sign_in", tone: "danger", to: "/admin/settings" });
  }
  const rules = input.rules ?? [];
  add({ id: "quota_exhausted", tone: "danger", count: rules.filter(exhausted).length, to: "/admin/quotas" });
  const providers = input.providers ?? [];
  add({
    id: "providers_out_of_credit",
    tone: "danger",
    count: providers.filter((provider) => provider.out_of_credit_at != null).length,
    to: "/admin/providers",
  });
  add({
    id: "providers_off",
    tone: "warn",
    count: providers.filter((provider) => !provider.is_active).length,
    to: "/admin/providers",
  });
  add({ id: "models_unpriced", tone: "warn", count: input.modelsNeedingPrice, to: "/admin/models" });
  add({
    id: "quota_near",
    tone: "warn",
    count: rules.filter((rule) => !exhausted(rule) && nearLimit(rule)).length,
    to: "/admin/quotas",
  });
  add({
    id: "quota_drift",
    tone: "warn",
    // Active rules only: an inactive rule's counter is nobody's concern.
    count: (input.health ?? []).filter(
      (row) => row.is_active && (row.difference === null || !ZERO.test(row.difference)),
    ).length,
    to: "/admin/quotas/health",
  });
  add({ id: "users_awaiting", tone: "warn", count: input.awaitingApproval, to: "/admin/users" });
  return items;
}
