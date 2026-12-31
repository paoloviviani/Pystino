import type { InputHTMLAttributes, ReactNode } from "react";
import { useId } from "react";
import { cx } from "../cx";

export interface CheckboxProps extends Omit<InputHTMLAttributes<HTMLInputElement>, "type"> {
  label: ReactNode;
  /** What the choice does, under its label. Announced as the description, not the name. */
  hint?: ReactNode;
  /** A bordered tile, for a grid of choices. */
  boxed?: boolean;
  /** The table-cell size, for choices inside a row. */
  dense?: boolean;
}

export type RadioProps = CheckboxProps;

/** A labelled checkbox: box aligned to the first line of the label, hint under the label. */
export function Checkbox(props: CheckboxProps) {
  return <Choice type="checkbox" {...props} />;
}

/** A labelled radio button, to the same contract as `Checkbox`. Group them in a `FieldGroup`. */
export function Radio(props: RadioProps) {
  return <Choice type="radio" {...props} />;
}

function Choice({
  type,
  label,
  hint,
  boxed = false,
  dense = false,
  className,
  disabled,
  ...rest
}: CheckboxProps & { type: "checkbox" | "radio" }) {
  const id = useId();
  const labelId = `${id}-label`;
  const hintId = `${id}-hint`;
  return (
    // The whole thing is the label, so a tile is clickable anywhere. The name
    // is then pointed at the label's own words, which keeps the hint out of it.
    <label
      className={cx(
        "flex items-start gap-2",
        dense ? "text-dense" : "text-control",
        disabled ? "cursor-not-allowed text-ink-muted" : "cursor-pointer",
        boxed && "rounded-md border border-line p-2 transition-colors hover:bg-hover",
        className,
      )}
    >
      <input
        type={type}
        // The box takes no part in baseline alignment, so a choice in a table
        // row lines up by its words with the text in the other cells.
        className="m-0 mt-px size-4 shrink-0 self-start accent-accent"
        disabled={disabled}
        aria-labelledby={hint && !rest["aria-label"] ? labelId : undefined}
        aria-describedby={hint ? hintId : undefined}
        {...rest}
      />
      <span className="min-w-0 self-baseline [overflow-wrap:anywhere]">
        <span id={labelId}>{label}</span>
        {hint ? (
          <span id={hintId} className="mt-0.5 block text-small text-ink-faint">
            {hint}
          </span>
        ) : null}
      </span>
    </label>
  );
}
