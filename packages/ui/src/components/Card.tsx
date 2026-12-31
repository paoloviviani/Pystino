import type { ReactNode } from "react";
import { cx } from "../cx";

export interface CardProps {
  title?: ReactNode;
  /** Right-aligned slot in the header: a period picker, a button, a count. */
  actions?: ReactNode;
  /** Small explanatory line under the title. */
  description?: ReactNode;
  /** Removes the body padding, for a card whose content is a full-bleed table. */
  flush?: boolean;
  children?: ReactNode;
}

export function Card({ title, actions, description, flush = false, children }: CardProps) {
  const hasBody = children !== undefined && children !== null && children !== false;

  const hasHeader = Boolean(title || actions);

  return (
    // Flat, with no rule under the header: the rule and the padding either side
    // of it left a band of empty card between a title and what it titles.
    <section className="overflow-hidden rounded-lg border border-line-quiet bg-surface shadow-sm">
      {hasHeader && (
        <header
          className={cx(
            "flex flex-wrap items-start justify-between gap-4 px-5 pt-4",
            !hasBody && "pb-4",
          )}
        >
          <div>
            {title && <h2 className="text-heading font-semibold leading-tight">{title}</h2>}
            {description && (
              <p className="mt-1 max-w-[75ch] text-control leading-normal text-ink-muted">{description}</p>
            )}
          </div>
          {actions && (
            // Not shrunk (which squashed the controls) but allowed onto its own
            // line — on a phone the Breakdown card's picker and Export button do
            // not fit beside the title, and a hard `shrink-0` used to cut the
            // last button off entirely.
            <div className="flex shrink-0 flex-wrap items-center gap-2">{actions}</div>
          )}
        </header>
      )}
      {hasBody && (
        <div
          className={cx(
            hasHeader ? "pt-3" : !flush && "pt-5",
            !flush && "px-5 pb-5",
          )}
        >
          {children}
        </div>
      )}
    </section>
  );
}
