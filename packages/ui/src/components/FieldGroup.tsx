import type { FieldsetHTMLAttributes, ReactNode } from "react";
import { useId } from "react";
import { cx } from "../cx";
import { hintClass, labelClass } from "./controls";

export interface FieldGroupProps extends FieldsetHTMLAttributes<HTMLFieldSetElement> {
  /** Names the group; a screen reader reads it with every control inside. */
  label: ReactNode;
  hint?: ReactNode;
  /** Hides the legend visibly, where the text beside the group already names it. */
  hideLabel?: boolean;
  /** A (?) beside the visible label. Kept outside the legend, so it is not part of the group's name. */
  tip?: ReactNode;
  children: ReactNode;
}

/** A labelled group of controls: a fieldset whose legend looks like any field label. */
export function FieldGroup({ label, hint, hideLabel = false, tip, children, className, ...rest }: FieldGroupProps) {
  const id = useId();
  const hintId = `${id}-hint`;
  return (
    // `min-inline-size: 0`: a fieldset defaults to `min-content`, which stops a
    // grid inside it from shrinking.
    <fieldset
      className={cx("m-0 [min-inline-size:0] border-0 p-0", className)}
      aria-describedby={hint ? hintId : undefined}
      {...rest}
    >
      {/* A legend takes no part in the fieldset's flex or grid gap, hence the margin. */}
      <legend className={cx(labelClass, hideLabel || tip ? "sr-only" : "mb-1.5 p-0")}>{label}</legend>
      {tip && !hideLabel ? (
        <div className={cx(labelClass, "mb-1.5 flex items-center gap-2")}>
          <span aria-hidden="true">{label}</span>
          {tip}
        </div>
      ) : null}
      {hint ? (
        <p id={hintId} className={cx(hintClass, "-mt-1 mb-1.5")}>
          {hint}
        </p>
      ) : null}
      <div className="flex flex-col gap-2">{children}</div>
    </fieldset>
  );
}
