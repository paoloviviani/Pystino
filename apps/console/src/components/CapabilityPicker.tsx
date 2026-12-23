import { Badge, Input } from "@llmp/ui";
import type { ReactNode } from "react";
import { useState } from "react";
import type { AdminModel } from "../lib/types";
import { CHIPS, CHECK_ITEM, CHECK_LIST, FIELD_LABEL, MUTED } from "../lib/layout";
import { m } from "../paraglide/messages.js";

/**
 * Everything about *describing* a model's capabilities, shared by the three
 * places that do it: the catalogue listing renders them, the Add dialog collects
 * them, and the model page edits them.
 *
 * Extracted when the model page arrived. Two copies of the vocabulary would be
 * the bug this whole design is meant to avoid — ADR 0031's point is that the
 * capability worth hearing about is the one the provider added last week, and a
 * second list is one that gets updated last.
 */

/**
 * What a model accepts, produces and can do.
 *
 * Three lists rather than a column of yes/no flags, because the provider
 * documents its feature set as open — "current values include json_mode,
 * reasoning and tools" — and a fixed set of checkboxes would silently hide
 * whatever it added last week (ADR 0031).
 *
 * An empty set reads "not stated", never "cannot". Nobody has described most
 * of these models yet, and rendering that as a row of crosses would turn an
 * absence of information into a claim.
 */
export function Capabilities({ model }: { model: AdminModel }) {
  const inputs = model.input_modalities.filter((item) => item !== "text");
  const shown = [...inputs, ...model.supported_features];

  if (shown.length === 0) {
    return <span className={MUTED}>{m["capabilities.not_stated"]()}</span>;
  }
  return (
    <div className={CHIPS}>
      {shown.map((item) => (
        <Badge key={item}>{item.replace(/_/g, " ")}</Badge>
      ))}
    </div>
  );
}

export const asList = (value: string): string[] =>
  value
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);

export interface Vocabulary {
  /** An enum value the API sends and receives. Never translated. */
  value: string;
  /**
   * A plain-English name for a value whose own name does not give it away, as
   * a message function: these are read inside a label, and a string in a
   * module-level constant is frozen against the language the page loaded in.
   */
  gloss?: () => string;
  /**
   * What to show in place of the raw value, for a value that is this
   * gateway's own and not a provider's word (so the operator reads a sentence).
   */
  label?: () => string;
  /** One line of help under the box. */
  help?: () => string;
  /**
   * An input modality the model must accept for this value to mean anything.
   * Without it the box is shown disabled, not hidden: a disabled box says the
   * option exists and what it waits for.
   */
  needs?: string;
}

/**
 * The values that get a checkbox.
 *
 * Not a design opinion: this is every value the reference provider's catalogue
 * actually uses, counted across all 107 models it offers. `input_modalities`
 * is never anything but text, image or audio; `supported_features` is never
 * anything but tools, json_mode or reasoning. A checkbox for a value no
 * provider emits is clutter, and one missing for a value they do emit is the
 * bug this is meant to avoid.
 *
 * The two extra output modalities come from this gateway's own model kinds
 * rather than from the catalogue — nothing in it produces embeddings or
 * images, but migration 0006 backfills both and an operator cataloguing such a
 * model by hand needs to say so.
 *
 * These lists are a convenience, never a filter. Anything outside them is
 * typed into the Other box and kept verbatim, which is the whole point of
 * ADR 0031: the capability most worth hearing about is the one the provider
 * added last week, and a vocabulary compiled today would discard exactly that.
 */
export const KNOWN_INPUTS: readonly Vocabulary[] = [
  { value: "text" },
  { value: "image", gloss: m["capability_picker.gloss.image"] },
  { value: "audio" },
];

export const KNOWN_OUTPUTS: readonly Vocabulary[] = [
  { value: "text" },
  { value: "audio" },
  { value: "image" },
  { value: "embeddings" },
];

export const KNOWN_FEATURES: readonly Vocabulary[] = [
  { value: "tools", gloss: m["capability_picker.gloss.tools"] },
  { value: "json_mode", gloss: m["capability_picker.gloss.json_mode"] },
  { value: "reasoning" },
  // This gateway's own capability (migration 0073), not a provider's: whether
  // the chat may show the model images returned by a tool, as `look_doc` does.
  {
    value: "tool_images",
    label: m["capability_picker.tool_images.label"],
    help: m["capability_picker.tool_images.help"],
    needs: "image",
  },
];

/**
 * A capability set: checkboxes for the values providers actually use, and a
 * comma-separated box for everything else.
 *
 * The Other box is not a fallback nobody is expected to reach. It is seeded
 * with whatever the import found that has no checkbox, so an unrecognised
 * capability is *visible and editable* rather than quietly absent — a value
 * with nowhere to render would be dropped by the first save, and the operator
 * would have destroyed information by opening a dialog and clicking Save.
 */
/**
 * The picker's fieldset, as Tailwind classes.
 *
 * A fieldset at all because the legend is what names the group for a screen
 * reader — the boxes are "image" and "audio", which mean nothing without
 * "Accepts" attached to them. Two rules travelled over from the CSS module
 * they used to live in:
 *
 * - `[min-inline-size:0]`: fieldsets default to `min-width: min-content`,
 *   which stops the grid inside from shrinking — a wide Other box would widen
 *   the whole card instead of wrapping. Arbitrary-property syntax because
 *   Tailwind ships `min-w-*` but no logical-property equivalent.
 * - The legend deliberately matches the field labels in `@llmp/ui` exactly:
 *   a legend that styled itself differently would read as a section heading
 *   rather than as the label of the control under it.
 */
const PICKER_FIELDSET = "grid [min-inline-size:0] gap-2 border-0 p-0 m-0";

export function CapabilityPicker({
  label,
  otherLabel,
  hint,
  known,
  value,
  onChange,
  inputs,
}: {
  label: string;
  otherLabel: string;
  hint: ReactNode;
  known: readonly Vocabulary[];
  value: string[];
  onChange: (next: string[]) => void;
  /** The model's input modalities, for the values that depend on one. */
  inputs?: readonly string[];
}) {
  const vocabulary = known.map((entry) => entry.value);

  // Seeded once, then owned by the input. Deriving this from `value` on every
  // render would fight the person typing: splitting on the comma they just
  // pressed and joining the result back removes it before they type the next
  // word. The dialog remounts this component when it loads a different model.
  const [other, setOther] = useState(() =>
    value.filter((item) => !vocabulary.includes(item)).join(", "),
  );

  // Set union rather than concatenation: typing a value into Other that also
  // has a checkbox should tick it, not list it twice.
  const emit = (ticked: string[], extras: string) =>
    onChange([...new Set([...ticked, ...asList(extras)])]);

  return (
    <fieldset className={PICKER_FIELDSET}>
      <legend className={FIELD_LABEL}>{label}</legend>
      <div className={CHECK_LIST}>
        {known.map((entry) => {
          const blocked = entry.needs !== undefined && !(inputs ?? []).includes(entry.needs);
          return (
            <label
              key={entry.value}
              className={entry.help ? `${CHECK_ITEM} col-span-full` : CHECK_ITEM}
            >
              <input
                type="checkbox"
                disabled={blocked}
                checked={value.includes(entry.value)}
                onChange={(event) =>
                  emit(
                    vocabulary.filter((item) =>
                      item === entry.value ? event.target.checked : value.includes(item),
                    ),
                    other,
                  )
                }
              />
              <span>
                {entry.label ? entry.label() : entry.value}
                {entry.gloss && <span className={MUTED}> ({entry.gloss()})</span>}
                {entry.help && (
                  <span className={`${MUTED} block`}>
                    {entry.help()}
                    {blocked && ` ${m["capability_picker.tool_images.needs_image"]()}`}
                  </span>
                )}
              </span>
            </label>
          );
        })}
      </div>
      <Input
        label={otherLabel}
        value={other}
        onChange={(event) => {
          setOther(event.target.value);
          emit(
            value.filter((item) => vocabulary.includes(item)),
            event.target.value,
          );
        }}
        placeholder={m["capability_picker.other_placeholder"]()}
        hint={hint}
      />
    </fieldset>
  );
}
