import { Combobox } from "@base-ui/react/combobox";
import { useId } from "react";

import { entityLabel } from "../lib/entities";
import { m } from "../paraglide/messages.js";

/**
 * A searchable list of types of data: the readable name, with the internal name
 * small beside it (it is what the policy stores and what logs show). Search
 * matches either. Base UI's Combobox supplies the keyboard and screen-reader
 * behaviour, and nests inside a Dialog.
 */
export function TypeCombobox({
  label,
  types,
  value,
  onChange,
  disabled = false,
}: {
  label: string;
  /** Internal names to offer. A selected name that is not among them stays listed. */
  types: string[];
  /** The selected internal name, or "" for none. */
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
}) {
  const id = useId();
  const items = [...new Set(value ? [...types, value] : types)].sort((a, b) =>
    entityLabel(a).localeCompare(entityLabel(b)),
  );
  return (
    <div className="flex min-w-0 flex-col gap-1">
      <label htmlFor={id} className="text-dense font-medium tracking-[0.01em] text-ink-muted">
        {label}
      </label>
      <Combobox.Root
        items={items}
        value={value || null}
        disabled={disabled}
        onValueChange={(next) => onChange(next ?? "")}
        itemToStringLabel={entityLabel}
        filter={(item: string, query: string) => {
          const wanted = query.trim().toLocaleLowerCase();
          return [entityLabel(item), item].some((s) => s.toLocaleLowerCase().includes(wanted));
        }}
        autoHighlight
      >
        <Combobox.Input
          id={id}
          placeholder={m["type_picker.placeholder"]()}
          className="w-full rounded-md border border-line bg-surface px-3 py-2 text-body text-ink placeholder:text-ink-faint hover:border-line-strong focus-visible:outline-none focus-visible:shadow-focus disabled:cursor-not-allowed disabled:bg-sunken max-[40rem]:text-[16px]"
        />
        <Combobox.Portal>
          <Combobox.Positioner sideOffset={4} className="z-50 outline-none">
            <Combobox.Popup className="max-h-[min(18rem,var(--available-height))] w-(--anchor-width) max-w-(--available-width) overflow-y-auto rounded-md border border-line bg-raised p-1.5 shadow-md outline-none">
              <Combobox.Empty>
                <p className="m-0 px-3 py-2 text-small text-ink-muted">
                  {m["type_picker.no_match"]()}
                </p>
              </Combobox.Empty>
              <Combobox.List>
                {(item: string) => (
                  <Combobox.Item
                    key={item}
                    value={item}
                    className="flex cursor-pointer flex-wrap items-baseline gap-x-2 rounded-sm px-3 py-2 text-control text-ink outline-none data-[highlighted]:bg-hover data-[selected]:font-semibold"
                  >
                    <span>{entityLabel(item)}</span>
                    {entityLabel(item) !== item && (
                      <code className="text-small font-normal break-all text-ink-faint">{item}</code>
                    )}
                  </Combobox.Item>
                )}
              </Combobox.List>
            </Combobox.Popup>
          </Combobox.Positioner>
        </Combobox.Portal>
      </Combobox.Root>
      {value && entityLabel(value) !== value && (
        <code className="text-small break-all text-ink-faint">{value}</code>
      )}
    </div>
  );
}
