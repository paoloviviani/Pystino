import type { ReactNode } from "react";

export interface SummaryStripProps {
  /** What the strip summarises, in words: "4 providers", "12 rules". */
  headline: ReactNode;
  /** The state beside the count: "all active", "2 over budget". */
  detail?: ReactNode;
  /** Actions on the right — usually relocated from the card header, never
   * duplicated from it. Two "Export CSV" buttons, one working while the table
   * loads and one not, is worse than the strip having none. */
  actions?: ReactNode;
  /** Whether there is something to summarise. The line reads the same either way. */
  active?: boolean;
  /**
   * The part of the state that needs the reader ("2 over budget", "1 unpriced"): it takes the
   * warning colour and a small glyph, so that colour is not the only signal. The rest of the
   * detail stays muted.
   */
  attention?: ReactNode;
}

/*
 * One line above a table: how many, and are they well. No fill and no icon
 * tile, because a block on every listing competes with the rows it introduces.
 */
export function SummaryStrip({ headline, detail, actions, attention }: SummaryStripProps) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 text-control">
        <div className="font-semibold text-ink">{headline}</div>
        {detail ? <div className="text-ink-muted">{detail}</div> : null}
        {attention ? (
          <div className="text-warn">
            <WarnGlyph />
            {attention}
          </div>
        ) : null}
      </div>
      {actions ? (
        <div className="flex shrink-0 flex-wrap items-center gap-2">{actions}</div>
      ) : null}
    </div>
  );
}

function WarnGlyph() {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 16 16"
      className="mr-1 inline-block size-3.5 align-[-0.15em]"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d="M8 2.5 14.5 13.5h-13zM8 6.5v3M8 11.6v.1" />
    </svg>
  );
}
