import type { ReactNode } from "react";

import { m } from "../paraglide/messages.js";
import { HowItWorks } from "./HowItWorks";
import { PageHeader } from "./PageHeader";
import { TabBar } from "./TabBar";

/** The head of a user's Privacy page: the title, and one tab per route. */

export type MyPrivacyTab = "pipelines" | "policies" | "test" | "redactions";

const TABS: { tab: MyPrivacyTab; to: string; label: () => string }[] = [
  { tab: "pipelines", to: "/privacy", label: m["my_privacy.tab.pipelines"] },
  { tab: "policies", to: "/privacy/policies", label: m["my_privacy.tab.policies"] },
  { tab: "test", to: "/privacy/test", label: m["my_privacy.tab.test"] },
  { tab: "redactions", to: "/privacy/redactions", label: m["my_privacy.tab.redactions"] },
];

export function MyPrivacyHeader({ tab, actions }: { tab: MyPrivacyTab; actions?: ReactNode }) {
  return (
    <>
      <PageHeader
        title={m["my_privacy.title"]()}
        subtitle={m["my_privacy.subtitle"]()}
        actions={
          <>
            <HowItWorks own />
            {actions}
          </>
        }
      />
      <TabBar
        label={m["privacy.tab.label"]()}
        tabs={TABS.map((item) => ({ to: item.to, label: item.label(), current: item.tab === tab }))}
      />
    </>
  );
}
