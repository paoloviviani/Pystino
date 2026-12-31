import type { ReactNode } from "react";
import { cx } from "../cx";

export interface NoticeProps {
  tone?: "info" | "warn" | "danger";
  title?: ReactNode;
  children: ReactNode;
}

/*
 * A pale wash with the semantic colour carried by the text and a tinted
 * hairline, not by a saturated background — a paragraph on cadmium yellow is
 * hard to read, and a report whose disclosures all shout has no way left to say
 * that one of them matters more (the reason the CSS Modules this replaces
 * gave). No coloured bar down the edge: a state is a colour, not a decoration
 * (design refresh, 2026-12).
 */
const TONES: Record<NonNullable<NoticeProps["tone"]>, string> = {
  info: "bg-sunken border-line-quiet",
  warn: "bg-warn-subtle text-warn border-warn/20",
  danger: "bg-danger-subtle text-danger border-danger/20",
};

/**
 * A caveat or an error, stated in place.
 *
 * The reporting API returns plain-language disclosures ("3 of 120 requests have
 * estimated token counts") and they are rendered through this, verbatim. Wording
 * a caveat twice — once in the API and once in the UI — is how the two end up
 * disagreeing about what the number means.
 */
export function Notice({ tone = "info", title, children }: NoticeProps) {
  return (
    <div
      className={cx(
        "rounded-md border px-4 py-3 text-body",
        "[&>*+*]:mt-1",
        TONES[tone],
      )}
      // Errors should interrupt; a caveat should not.
      role={tone === "danger" ? "alert" : "note"}
    >
      {title && <p className="font-semibold">{title}</p>}
      {/* A warning's colour is for its heading; a paragraph of it reads better in ink. */}
      <div className={tone === "warn" ? "text-ink" : undefined}>{children}</div>
    </div>
  );
}
