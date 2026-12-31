import type { ReactNode } from "react";

export interface PageHeaderProps {
  title: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  /** A section of a page that has its own heading above it: an h2, not the title. */
  level?: "page" | "section";
}

export function PageHeader({ title, subtitle, actions, level = "page" }: PageHeaderProps) {
  return (
    // The actions sit level with the title, not at the foot of a wrapped
    // subtitle; on a phone, where they cannot, they follow the subtitle.
    <header className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
      {level === "section" ? (
        <h2 className="text-heading font-semibold leading-tight">{title}</h2>
      ) : (
        <h1 className="min-w-0 text-title font-bold leading-tight tracking-[-0.02em] [overflow-wrap:anywhere]">
          {title}
        </h1>
      )}
      {actions && (
        <div className="flex flex-wrap items-center gap-2 max-sm:order-last">{actions}</div>
      )}
      {subtitle && (
        <div className="-mt-1 basis-full">
          <p className="max-w-[75ch] text-body text-ink-muted">{subtitle}</p>
        </div>
      )}
    </header>
  );
}
