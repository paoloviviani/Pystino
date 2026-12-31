import type { ReactNode } from "react";
import { useState } from "react";
import { cx } from "../cx";

export interface DisclosureProps {
  summary: ReactNode;
  /** A muted aside after the summary. */
  hint?: ReactNode;
  children: ReactNode;
  /** Controlled: pair it with `onToggle`. */
  open?: boolean;
  defaultOpen?: boolean;
  onToggle?: (open: boolean) => void;
  /** Keeps it open: the summary does not close it (it holds something that will be sent). */
  locked?: boolean;
  /** Body at the left edge rather than indented to the summary's text. */
  flush?: boolean;
  /** The table-cell size, for a fold inside a row. */
  dense?: boolean;
}

/**
 * A folded section. A native `<details>`, so it is keyboard-operable and
 * announced with no code here; only the chevron is drawn.
 */
export function Disclosure({
  summary,
  hint,
  children,
  open,
  defaultOpen = false,
  onToggle,
  locked = false,
  flush = false,
  dense = false,
}: DisclosureProps) {
  const [own, setOwn] = useState(defaultOpen);
  return (
    <details
      className="group"
      open={open ?? own}
      onToggle={(event) => {
        setOwn(event.currentTarget.open);
        onToggle?.(event.currentTarget.open);
      }}
    >
      <summary
        className={cx(
          "flex cursor-pointer list-none items-start gap-1.5 rounded-sm select-none focus-visible:outline-none focus-visible:shadow-focus [&::-webkit-details-marker]:hidden",
          dense ? "text-dense" : "text-control font-medium",
        )}
        onClick={(event) => {
          if (locked) event.preventDefault();
        }}
      >
        <svg
          aria-hidden="true"
          viewBox="0 0 16 16"
          className="mt-px size-4 shrink-0 text-ink-muted transition-transform group-open:rotate-90"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinecap="round"
          strokeLinejoin="round"
        >
          <path d="m6 4 4 4-4 4" />
        </svg>
        {/* Baseline-aligned, so a fold in a table row lines up by its words. */}
        <span className="min-w-0 self-baseline [overflow-wrap:anywhere]">
          {summary}
          {hint ? <span className="ml-2 font-normal text-ink-muted">{hint}</span> : null}
        </span>
      </summary>
      <div className={cx("mt-3 flex flex-col gap-3", !flush && "pl-5.5")}>{children}</div>
    </details>
  );
}
