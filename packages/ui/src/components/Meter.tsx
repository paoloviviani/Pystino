import { cx } from "../cx";

export interface MeterProps {
  /** Spent so far, in the same unit as `limit`. */
  value: number;
  limit: number;
  /**
   * Held for requests that are still running and not yet spent, in the same
   * unit. Drawn as a hatched segment after the solid, spent part: the quota
   * counts it (a user is refused when spent plus reserved reaches the limit),
   * but it is not money gone, and the real cost replaces it when the request
   * ends.
   */
  reserved?: number;
  /** What the hatched segment is called, in the legend under the bar. */
  reservedLabel?: string;
  /** Announced to assistive technology, which cannot see the bar. */
  label: string;
  /** Shown beside the bar. Pre-formatted by the caller — this does no maths on money. */
  caption?: string;
}

/**
 * A budget bar.
 *
 * Deliberately takes numbers, not the money strings the API returns: the ratio
 * is a *visual* quantity and a rounding error in a bar's width harms nobody,
 * whereas converting an amount to a float to display it would. The caller
 * formats the exact figure into `caption` and passes the approximation here.
 *
 * The track keeps its **fixed width** - 10rem, widened from the 7rem the CSS
 * Modules used at the operator's asking, and still one width everywhere: it
 * was flexible once, captions differ in width, and two bars both at 40% that
 * are not the same length cannot be compared - which is the only thing a
 * column of these is for.
 */
export function Meter({ value, limit, reserved = 0, reservedLabel, label, caption }: MeterProps) {
  const share = (amount: number) =>
    limit > 0 ? Math.min(Math.max(amount, 0) / limit, 1) : amount > 0 ? 1 : 0;
  const spentRatio = share(value);
  // The tone and the announced value follow spent plus reserved: that is the
  // figure the limit is judged on, so a bar that is all hatching is "near".
  const ratio = share(value + Math.max(reserved, 0));
  const reservedRatio = Math.max(ratio - spentRatio, 0);
  const percent = Math.round(ratio * 100);
  const tone = ratio >= 1 ? "over" : ratio >= 0.8 ? "near" : "under";
  const toneFill = cx(
    tone === "under" && "bg-ok",
    tone === "near" && "bg-yellow",
    tone === "over" && "bg-danger",
  );
  const toneInk = cx(tone === "under" && "text-ok", tone === "near" && "text-yellow", tone === "over" && "text-danger");
  const hatched = {
    backgroundImage: "repeating-linear-gradient(135deg, currentColor 0 2px, transparent 2px 5px)",
  };
  const showReserved = reservedRatio > 0 && reservedLabel;
  const valueText = [caption, showReserved ? reservedLabel : undefined].filter(Boolean).join(", ");

  return (
    <div className="flex flex-col items-start gap-1">
      <div
        className="h-2.5 w-40 overflow-hidden rounded-sm border border-line bg-surface"
        role="meter"
        aria-valuenow={percent}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-label={label}
        aria-valuetext={valueText || undefined}
      >
        <div className="flex h-full">
          <div
            data-segment="spent"
            className={cx("h-full transition-[width] duration-200", toneFill)}
            style={{ width: `${spentRatio * 100}%` }}
          />
          {reservedRatio > 0 && (
            <div
              data-segment="reserved"
              className={cx("h-full transition-[width] duration-200", toneInk)}
              style={{ width: `${reservedRatio * 100}%`, ...hatched }}
            />
          )}
        </div>
      </div>
      {caption && (
        // Under the bar, not beside it: stacked, the cell's width demand is
        // `max(bar, caption)` and no font metric or locale can make the caption
        // compete with the bar for horizontal space.
        <span className="text-dense whitespace-nowrap text-ink-muted tabular-nums">{caption}</span>
      )}
      {showReserved && (
        <span className="text-dense flex items-center gap-1.5 whitespace-nowrap text-ink-muted">
          <span
            aria-hidden="true"
            data-segment="reserved-key"
            className={cx("inline-block h-2.5 w-4 rounded-sm border border-line", toneInk)}
            style={hatched}
          />
          {reservedLabel}
        </span>
      )}
    </div>
  );
}
