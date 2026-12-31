import type { ButtonHTMLAttributes, ReactNode } from "react";
import { cx } from "../cx";

export type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";

/** Two sizes, and only two: the default, and `sm` for a button inside a dense row. */
export type ButtonSize = "md" | "sm";

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
  /**
   * Shows a busy state and disables the button.
   *
   * Separate from `disabled` on purpose: a screen reader should hear "busy",
   * not "unavailable", and the two mean different things to someone deciding
   * whether to wait or to give up.
   */
  busy?: boolean;
  /** Red text for a quiet button that destroys something (Delete, Revoke, Remove). */
  tone?: "danger";
  children?: ReactNode;
}

/*
 * `rounded-lg`, not the pill ADR 0047 chose: ADR 0077 keeps that shape for
 * status pills and moves buttons to the chat's rectangle-with-soft-corners,
 * which is what `overlay/styles.ts`'s `PRIMARY`/`SECONDARY` already draw in
 * the chat (Cerea's `src/lib/components/overlay/styles.ts`).
 *
 * `duration-*` takes a raw number in Tailwind v4, so this reads as the same
 * value the CSS Modules used (120ms).
 */
const VARIANTS: Record<ButtonVariant, string> = {
  // The one place blue is a fill rather than a tint (the chat's `PRIMARY`).
  // The previous outline-ring primary read as secondary once every button
  // shared one radius — a page can have one button that means "press this",
  // and a ring around plain surface was not it. The border matches the fill
  // so it stays invisible, the same trick `danger` already used to keep every
  // variant at one footprint. Text is the literal `text-white`, not
  // `text-ink-inverse`: `--colour-accent-solid` is pinned to the same blue in
  // both themes (tokens.css), so its label has to be pinned too — the inverse
  // token follows the theme and would go near-black on a fill that never does.
  primary: "border-accent-solid bg-accent-solid text-white hover:bg-accent-solid-hover",
  secondary: "bg-surface border-line-strong text-ink hover:bg-hover",
  ghost: "bg-transparent border-transparent text-ink-muted hover:bg-hover hover:text-ink",
  danger: "bg-danger border-danger text-ink-inverse hover:brightness-92",
};

/*
 * `tone="danger"` on a quiet button: its own text and hover, chosen instead of the variant's.
 * A `text-danger` class added on top never won, because two colour utilities are settled by their
 * order in the stylesheet, not in the class list. The filled variants have no quiet ink to replace.
 */
const DANGER_TONE: Partial<Record<ButtonVariant, string>> = {
  secondary: "bg-surface border-line-strong text-danger hover:bg-danger-subtle",
  ghost: "bg-transparent border-transparent text-danger hover:bg-danger-subtle",
};

const SIZES: Record<ButtonSize, string> = {
  md: "px-3.5 py-1.5 text-control",
  sm: "px-2.5 py-1 text-dense",
};

/**
 * A button's look, for a link that acts as a button (a router `Link` to an
 * editor, say), so it reads as enabled exactly like its neighbours.
 */
export function buttonClasses(
  variant: ButtonVariant = "secondary",
  size: ButtonSize = "md",
  tone?: "danger",
): string {
  return cx(
    "inline-flex items-center justify-center gap-2 rounded-lg border",
    "font-medium leading-tight whitespace-nowrap no-underline",
    SIZES[size],
    "cursor-pointer transition-colors duration-120",
    "focus-visible:outline-none focus-visible:shadow-focus",
    "disabled:cursor-not-allowed disabled:opacity-55",
    "aria-busy:cursor-progress",
    (tone && DANGER_TONE[variant]) || VARIANTS[variant],
  );
}

export function Button({
  variant = "secondary",
  size = "md",
  busy = false,
  tone,
  disabled,
  className,
  children,
  ...rest
}: ButtonProps) {
  return (
    <button
      // `type` defaults to "submit" inside a form, which turns any stray button
      // into an accidental form submission. Explicit unless overridden.
      type="button"
      className={cx(buttonClasses(variant, size, tone), className)}
      disabled={disabled || busy}
      aria-busy={busy || undefined}
      {...rest}
    >
      {children}
    </button>
  );
}
