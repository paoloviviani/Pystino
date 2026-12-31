import { Link } from "react-router";

/**
 * The console's one tab bar: underlined, wrapping rather than overflowing on a
 * phone. The class names are exported for a tab list that is not made of links
 * (the model catalogue's in-page `role="tab"` buttons), so the two cannot drift.
 */
export const TAB_BASE = "-mb-px border-b-2 px-3 text-body max-[40rem]:px-2";
export const TAB_ON = "border-accent font-semibold text-ink";
export const TAB_OFF = "border-transparent text-ink-muted hover:text-ink";

export interface Tab {
  to: string;
  label: string;
  current: boolean;
}

export function TabBar({ label, tabs }: { label: string; tabs: Tab[] }) {
  return (
    <nav aria-label={label} className="border-b border-line">
      <ul className="m-0 flex list-none flex-wrap gap-1 p-0 max-[40rem]:gap-0">
        {tabs.map((tab) => (
          <li key={tab.to}>
            <Link
              to={tab.to}
              aria-current={tab.current ? "page" : undefined}
              className={`${TAB_BASE} inline-block py-2 no-underline ${tab.current ? TAB_ON : TAB_OFF}`}
            >
              {tab.label}
            </Link>
          </li>
        ))}
      </ul>
    </nav>
  );
}
