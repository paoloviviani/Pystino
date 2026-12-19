/**
 * The way into administration: what needs a look.
 *
 * Not a menu. The sidebar already lists every screen, and a page of cards that
 * repeated it said nothing the sidebar did not. This page says whether there is
 * anything to do, from facts each other screen already holds: privacy off, no
 * way to sign in, a quota at its limit, a provider out of credit or switched
 * off, models with no price, drifting counters, users waiting for approval.
 *
 * An item is raised only from a fact that loaded. A source that is still
 * loading, or that this account could not read, raises nothing: the page never
 * says "all clear" on the strength of a request that has not answered, and it
 * says so while any source is still pending.
 */

import { Card, EmptyState, Notice, Spinner } from "@llmp/ui";
import { Link } from "react-router";

import { PageHeader } from "../components/PageHeader";
import {
  useIdentityProviders,
  useLimits,
  useModels,
  useProviders,
  useQuotaHealth,
  useRedactionStatus,
  useUserStatusCounts,
} from "../lib/admin";
import { attentionItems, type AttentionItem } from "../lib/attention";
import { PAGE } from "../lib/layout";
import { m } from "../paraglide/messages.js";

/** The sentence for an item, from its id and count. */
function describe(item: AttentionItem): { title: string; detail: string; link: string } {
  const count = item.count ?? 0;
  switch (item.id) {
    case "privacy_off":
      return {
        title: m["admin_summary.privacy_off.title"](),
        detail: m["admin_summary.privacy_off.detail"](),
        link: m["admin_summary.privacy_off.link"](),
      };
    case "no_sign_in":
      return {
        title: m["admin_summary.no_sign_in.title"](),
        detail: m["admin_summary.no_sign_in.detail"](),
        link: m["admin_summary.no_sign_in.link"](),
      };
    case "quota_exhausted":
      return {
        title: m["admin_summary.quota_exhausted.title"]({ count }),
        detail: m["admin_summary.quota_exhausted.detail"](),
        link: m["admin_summary.quota_exhausted.link"](),
      };
    case "providers_out_of_credit":
      return {
        title: m["admin_summary.providers_out_of_credit.title"]({ count }),
        detail: m["admin_summary.providers_out_of_credit.detail"](),
        link: m["admin_summary.providers_out_of_credit.link"](),
      };
    case "providers_off":
      return {
        title: m["admin_summary.providers_off.title"]({ count }),
        detail: m["admin_summary.providers_off.detail"](),
        link: m["admin_summary.providers_off.link"](),
      };
    case "models_unpriced":
      return {
        title: m["admin_summary.models_unpriced.title"]({ count }),
        detail: m["admin_summary.models_unpriced.detail"](),
        link: m["admin_summary.models_unpriced.link"](),
      };
    case "quota_near":
      return {
        title: m["admin_summary.quota_near.title"]({ count }),
        detail: m["admin_summary.quota_near.detail"](),
        link: m["admin_summary.quota_near.link"](),
      };
    case "quota_drift":
      return {
        title: m["admin_summary.quota_drift.title"]({ count }),
        detail: m["admin_summary.quota_drift.detail"](),
        link: m["admin_summary.quota_drift.link"](),
      };
    default:
      return {
        title: m["admin_summary.users_awaiting.title"]({ count }),
        detail: m["admin_summary.users_awaiting.detail"](),
        link: m["admin_summary.users_awaiting.link"](),
      };
  }
}

export function Admin() {
  const redaction = useRedactionStatus();
  const identity = useIdentityProviders();
  const providers = useProviders();
  const models = useModels({ limit: 1 });
  const limits = useLimits();
  const health = useQuotaHealth();
  const counts = useUserStatusCounts();

  const sources = [redaction, identity, providers, models, limits, health, counts];
  const loading = sources.some((source) => source.isPending);

  const modelCounts = models.data?.counts;
  const items = attentionItems({
    privacyEnabled: redaction.data?.enabled,
    identityProviderCount: Array.isArray(identity.data) ? identity.data.length : undefined,
    providers: providers.data?.items,
    modelsNeedingPrice: modelCounts
      ? Object.values(modelCounts).reduce((sum, entry) => sum + entry.needs_price, 0)
      : undefined,
    rules: limits.data?.items,
    health: Array.isArray(health.data?.windows) ? health.data.windows : undefined,
    awaitingApproval: counts.data?.awaiting_approval,
  });
  // A source that failed is not a source that said all is well.
  const unread = sources.filter((source) => source.isError).length;

  return (
    <div className={PAGE}>
      <PageHeader title={m["admin.heading"]()} subtitle={m["admin.subtitle"]()} />

      {unread > 0 && (
        <Notice tone="warn" title={m["admin_summary.unread.title"]()}>
          {m["admin_summary.unread.body"]({ count: unread })}
        </Notice>
      )}

      {items.length > 0 ? (
        <Card flush>
          <ul className="m-0 flex list-none flex-col p-0" aria-label={m["admin_summary.list_label"]()}>
            {items.map((item) => {
              const text = describe(item);
              return (
                <li
                  key={item.id}
                  data-item={item.id}
                  className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 border-b border-line px-5 py-4 last:border-b-0"
                >
                  <div className="min-w-0">
                    <div className="font-semibold">
                      {item.tone === "danger" && (
                        <span className="sr-only">{m["admin_summary.urgent"]()} </span>
                      )}
                      {text.title}
                    </div>
                    <div className="text-dense text-ink-muted">{text.detail}</div>
                  </div>
                  <Link className="underline" to={item.to}>
                    {text.link}
                  </Link>
                </li>
              );
            })}
          </ul>
        </Card>
      ) : loading ? (
        <Spinner label={m["admin_summary.loading"]()} />
      ) : unread === 0 ? (
        <EmptyState
          title={m["admin_summary.clear.title"]()}
          detail={m["admin_summary.clear.detail"]()}
        />
      ) : null}
    </div>
  );
}
