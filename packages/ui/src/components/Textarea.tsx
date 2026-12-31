import type { ReactNode, TextareaHTMLAttributes } from "react";
import { useId } from "react";
import { cx } from "../cx";
import { controlClass, errorClass, hintClass, labelClass } from "./controls";

export interface TextareaProps extends TextareaHTMLAttributes<HTMLTextAreaElement> {
  label: ReactNode;
  hideLabel?: boolean;
  hint?: ReactNode;
  error?: ReactNode;
}

/** A labelled multi-line field, to the same label, hint and error contract as `Input`. */
export function Textarea({ label, hideLabel = false, hint, error, className, ...rest }: TextareaProps) {
  const id = useId();
  const hintId = `${id}-hint`;
  const errorId = `${id}-error`;

  return (
    <div className="flex flex-col gap-1">
      <label className={cx(labelClass, hideLabel && "sr-only")} htmlFor={id}>
        {label}
      </label>
      <textarea
        id={id}
        className={controlClass(cx("resize-y", error ? "border-danger" : undefined, className))}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? errorId : hint ? hintId : undefined}
        {...rest}
      />
      {error ? (
        <p id={errorId} className={errorClass}>
          {error}
        </p>
      ) : hint ? (
        <p id={hintId} className={hintClass}>
          {hint}
        </p>
      ) : null}
    </div>
  );
}
