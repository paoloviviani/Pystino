import { Button, Card, Notice, Select, Spinner, Table } from "@llmp/ui";
import type { Column } from "@llmp/ui";
import { useState } from "react";
import {
  useAliases,
  useGroups,
  useModelAccess,
  useModels,
  useSetGroupSearchBackend,
} from "../lib/admin";
import { CHIPS, MUTED } from "../lib/layout";
import { MAX_LIMIT } from "../lib/paging";
import type { AdminGroup } from "../lib/types";
import { m } from "../paraglide/messages.js";

/**
 * Who searches with what: one row per group, one choice per group.
 *
 * Granting a backend and choosing it for a group used to be two cards that
 * could disagree. Choosing now grants (ADR 0136, amendment), so the only thing
 * left to tick is "also allowed": other backends a program may name itself.
 */

/** The current default when nothing listed carries its name. */
const UNLISTED = "unlisted";

/** A name a group can search with: a backend's model, or an alias of one. */
interface Backend {
  id: string;
  name: string;
  /** Whether it would serve a request now. */
  usable: boolean;
  grantedTo: string[];
}

export function SearchGroups() {
  const models = useModels({ limit: MAX_LIMIT }, { kind: "search" });
  const aliases = useAliases();
  const groups = useGroups();
  const choose = useSetGroupSearchBackend();
  const access = useModelAccess();
  const [unfolded, setUnfolded] = useState<string | null>(null);

  const backends: Backend[] = [
    ...(models.data?.items ?? [])
      .filter((model) => model.kind === "search")
      .map((model) => ({
        id: model.id,
        name: model.name,
        usable: model.is_active && model.provider_is_active,
        grantedTo: model.granted_to,
      })),
    ...(aliases.data ?? [])
      .filter((alias) => alias.kind === "search")
      .map((alias) => ({
        id: alias.id,
        name: alias.name,
        usable: alias.is_active && alias.status === "available",
        grantedTo: alias.granted_to,
      })),
  ];
  // One change at a time: the controls keep their focus and ignore input until
  // the answer and the fresh listings are in.
  const busy = choose.isPending || access.isPending;
  const rows = groups.data?.items ?? [];

  const others = (group: AdminGroup) =>
    backends.filter((model) => model.name !== group.search_backend);
  const extras = (group: AdminGroup) =>
    others(group).filter((model) => model.grantedTo.includes(group.name));
  // With one backend there is nothing else to allow, unless an old grant says
  // otherwise and somebody has to be able to see it and take it away.
  const showAlso =
    backends.filter((model) => model.usable).length > 1 ||
    rows.some((group) => extras(group).length > 0);

  const columns: Column<AdminGroup>[] = [
    {
      key: "group",
      header: m["admin_search.groups.column.group"](),
      render: (group) => <span className="font-medium">{group.name}</span>,
    },
    {
      key: "backend",
      header: m["admin_search.groups.column.backend"](),
      render: (group) => {
        const current = backends.find((model) => model.name === group.search_backend);
        const offered = backends.filter((model) => model.usable || model === current);
        const saved = current?.id ?? (group.search_backend ? UNLISTED : "");
        // While this row is being saved, show what was asked for.
        const value =
          choose.isPending && choose.variables.groupId === group.id
            ? (choose.variables.modelId ?? "")
            : saved;
        return (
          <div className="w-60 max-w-full">
            <Select
              label={m["admin_search.groups.select_label"]({ group: group.name })}
              hideLabel
              value={value}
              aria-disabled={busy}
              className="aria-disabled:cursor-progress aria-disabled:opacity-60"
              onChange={(event) => {
                if (busy) return;
                access.reset();
                choose.mutate({
                  groupId: group.id,
                  modelId: event.target.value === "" ? null : event.target.value,
                });
              }}
            >
              <option value="">{m["admin_search.groups.off"]()}</option>
              {saved === UNLISTED && <option value={UNLISTED}>{group.search_backend}</option>}
              {offered.map((model) => (
                <option key={model.id} value={model.id}>
                  {model.name}
                </option>
              ))}
            </Select>
            {!group.search_backend && extras(group).length > 0 && (
              <p className={`${MUTED} mt-1 text-small`}>
                {m["admin_search.groups.named_only"]()}
              </p>
            )}
          </div>
        );
      },
    },
  ];

  if (showAlso) {
    columns.push({
      key: "also",
      header: m["admin_search.groups.column.also"](),
      render: (group) => {
        const open = unfolded === group.id;
        const granted = extras(group);
        const chips = others(group).filter((model) => model.usable || granted.includes(model));
        return (
          <div className="flex flex-wrap items-center gap-2">
            {open ? (
              <div
                role="group"
                aria-label={m["admin_search.groups.chips_label"]({ group: group.name })}
                className={CHIPS}
              >
                {chips.map((model) => (
                  <label
                    key={model.id}
                    className="flex cursor-pointer items-center gap-1.5 rounded-full border border-line px-2.5 py-1 text-dense font-medium transition-colors has-[:checked]:border-accent/25 has-[:checked]:bg-accent-subtle has-[:checked]:text-accent"
                  >
                    <input
                      type="checkbox"
                      className="size-3"
                      checked={
                        access.isPending &&
                        access.variables.groupId === group.id &&
                        access.variables.modelId === model.id
                          ? access.variables.grant
                          : granted.includes(model)
                      }
                      aria-disabled={busy}
                      onChange={(event) => {
                        if (busy) return;
                        choose.reset();
                        access.mutate({
                          groupId: group.id,
                          modelId: model.id,
                          grant: event.target.checked,
                        });
                      }}
                    />
                    {model.name}
                  </label>
                ))}
              </div>
            ) : granted.length > 0 ? (
              <span>{granted.map((model) => model.name).join(", ")}</span>
            ) : (
              <span className={MUTED}>{m["admin_search.groups.none"]()}</span>
            )}
            {chips.length > 0 && (
              <Button
                variant="ghost"
                size="sm"
                aria-expanded={open}
                aria-label={
                  open
                    ? m["admin_search.groups.done_label"]({ group: group.name })
                    : m["admin_search.groups.change_label"]({ group: group.name })
                }
                onClick={() => setUnfolded(open ? null : group.id)}
              >
                {open ? m["admin_search.groups.done"]() : m["admin_search.groups.change"]()}
              </Button>
            )}
          </div>
        );
      },
    });
  }

  const error = choose.error ?? access.error ?? aliases.error;

  return (
    <Card
      title={m["admin_search.groups.heading"]()}
      description={
        <>
          <span className="block">{m["admin_search.groups.intro"]()}</span>
          {showAlso && <span className="block">{m["admin_search.groups.also_how"]()}</span>}
        </>
      }
      flush
    >
      {error ? (
        <div className="p-4">
          <Notice tone="danger" title={m["admin_search.groups.error_title"]()}>
            {/* i18n: server text, the API's own error message. */}
            {error instanceof Error ? error.message : m["admin_search.unknown_error"]()}
          </Notice>
        </div>
      ) : null}
      {groups.isPending || models.isPending || aliases.isPending ? (
        <div className="p-6">
          <Spinner label={m["admin_search.groups.loading"]()} />
        </div>
      ) : (
        <Table
          stack
          columns={columns}
          rows={rows}
          rowKey={(row) => row.id}
          empty={m["admin_search.groups.empty"]()}
        />
      )}
    </Card>
  );
}
