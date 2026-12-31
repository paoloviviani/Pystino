import { m } from "../paraglide/messages.js";
import { TabBar } from "./TabBar";

export type QuotasTab = "rules" | "usage" | "health";

const TABS: { tab: QuotasTab; to: string; label: () => string }[] = [
  { tab: "rules", to: "/admin/quotas", label: m["quotas.tab.rules"] },
  { tab: "usage", to: "/admin/quotas/usage", label: m["quotas.tab.usage"] },
  { tab: "health", to: "/admin/quotas/health", label: m["quotas.tab.health"] },
];

/**
 * The three views of quotas on one page: the rules, what each user has used
 * (where a quota is reset), and whether the counters agree with the ledger.
 * They were two screens and a panel at the foot of one, and the reset for a
 * rule lived on a different screen from the rule.
 */
export function QuotasTabs({ tab }: { tab: QuotasTab }) {
  return (
    <TabBar
      label={m["quotas.tab.label"]()}
      tabs={TABS.map((item) => ({ to: item.to, label: item.label(), current: item.tab === tab }))}
    />
  );
}
