import { Notice } from "@llmp/ui";
import { Link } from "react-router";

import { useRedactionStatus } from "../lib/admin";

import { PageHeader } from "./PageHeader";
import { HowItWorks } from "./HowItWorks";
import { m } from "../paraglide/messages.js";
import { TabBar } from "./TabBar";

/**
 * The head of the administrator's Privacy area: the title and the tabs
 * (ADR 0113). Pipelines say when and how; redaction policies say what to find
 * and hide; classifiers are decision models a rule can ask; the redaction
 * service is what finds; Test runs the real path.
 */

export type PrivacyTab = "pipelines" | "policies" | "classifiers" | "service" | "test";

const TABS: { tab: PrivacyTab; to: string; label: () => string }[] = [
  { tab: "pipelines", to: "/admin/privacy", label: m["privacy.tab.pipelines"] },
  { tab: "policies", to: "/admin/privacy/policies", label: m["privacy.tab.policies"] },
  { tab: "classifiers", to: "/admin/privacy/classifiers", label: m["privacy.tab.classifiers"] },
  { tab: "service", to: "/admin/privacy/detectors", label: m["privacy.tab.service"] },
  { tab: "test", to: "/admin/privacy/test", label: m["privacy.tab.test"] },
];

export function PrivacyHeader({
  tab,
  actions,
  lead,
}: {
  tab: PrivacyTab;
  actions?: React.ReactNode;
  /** What the open tab is for, in the voice of a page's subtitle. */
  lead?: React.ReactNode;
}) {
  const status = useRedactionStatus();
  return (
    <div className="flex flex-col gap-3">
      {/* Across the whole Privacy area while it is off: strictly false, so a status
          that has not loaded (or is not shaped like one) never raises it. */}
      {/* Not on the Pipelines tab: the master switch sits right under the title
          there and says the same thing, in red while it is off. */}
      {status.data?.enabled === false && tab !== "pipelines" && (
        <Notice tone="danger" title={m["privacy.off_banner.title"]()}>
          {m["privacy.off_banner.body"]()}{" "}
          <Link to="/admin/privacy" className="underline">
            {m["privacy.off_banner.link"]()}
          </Link>
        </Notice>
      )}
      <PageHeader
        title={m["privacy.area.title"]()}
        actions={
          <>
            <HowItWorks />
            {actions}
          </>
        }
      />
      <TabBar
        label={m["privacy.tab.label"]()}
        tabs={TABS.map((item) => ({ to: item.to, label: item.label(), current: item.tab === tab }))}
      />
      {lead && <p className="m-0 max-w-[75ch] text-body text-ink-muted">{lead}</p>}
    </div>
  );
}
