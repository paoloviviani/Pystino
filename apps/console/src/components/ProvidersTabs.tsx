import { m } from "../paraglide/messages.js";
import { TabBar } from "./TabBar";

export type ProvidersTab = "providers" | "catalogue";

const TABS: { tab: ProvidersTab; to: string; label: () => string }[] = [
  { tab: "providers", to: "/admin/providers", label: () => m["admin_providers.tab.providers"]() },
  { tab: "catalogue", to: "/admin/providers/catalogue", label: () => m["admin_providers.tab.catalogue"]() },
];

export function ProvidersTabs({ tab }: { tab: ProvidersTab }) {
  return (
    <TabBar
      label={m["admin_providers.tab.label"]()}
      tabs={TABS.map((item) => ({ to: item.to, label: item.label(), current: item.tab === tab }))}
    />
  );
}
