import { Link } from "react-router";

import { m } from "../paraglide/messages.js";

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
    <nav aria-label={m["quotas.tab.label"]()} className="border-b border-line">
      <ul className="m-0 flex list-none flex-wrap gap-1 p-0">
        {TABS.map((item) => (
          <li key={item.tab}>
            <Link
              to={item.to}
              aria-current={item.tab === tab ? "page" : undefined}
              className={`-mb-px inline-block border-b-2 px-3 py-2 text-control no-underline ${
                item.tab === tab
                  ? "border-accent font-semibold text-ink"
                  : "border-transparent text-ink-muted hover:text-ink"
              }`}
            >
              {item.label()}
            </Link>
          </li>
        ))}
      </ul>
    </nav>
  );
}
