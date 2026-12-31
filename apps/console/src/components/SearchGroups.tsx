import { Button, Card, Notice, Select, Spinner, Table } from "@llmp/ui";
import type { Column } from "@llmp/ui";
import { useState } from "react";
import { useGroups, useModelAccess, useModels, useSetGroupSearchBackend } from "../lib/admin";
import { CHIPS, MUTED } from "../lib/layout";
import type { AdminGroup, AdminModel } from "../lib/types";
import { m } from "../paraglide/messages.js";

/**
 * Who searches with what: one row per group, one choice per group.
 *
 * Granting a backend and choosing it for a group used to be two cards that
 * could disagree. Choosing now grants (ADR 0136, amendment), so the only thing
 * left to tick is "also allowed": other backends a program may name itself.
 */

/** The current default when no listed model carries its name (an alias). */
const UNLISTED = "unlisted";

const usable = (model: AdminModel) => model.is_active && model.provider_is_active;

export function SearchGroups() {
  const models = useModels();
  const groups = useGroups();
  const choose = useSetGroupSearchBackend();
  const access = useModelAccess();
  const [unfolded, setUnfolded] = useState<string | null>(null);

  const backends = (models.data?.items ?? []).filter((model) => model.kind === "search");
  const rows = groups.data?.items ?? [];

  const others = (group: AdminGroup) =>
    backends.filter((model) => model.name !== group.search_backend);
  const extras = (group: AdminGroup) =>
    others(group).filter((model) => model.granted_to.includes(group.name));
  // With one backend there is nothing else to allow, unless an old grant says
  // otherwise and somebody has to be able to see it and take it away.
  const showAlso = backends.length > 1 || rows.some((group) => extras(group).length > 0);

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
        const offered = backends.filter((model) => usable(model) || model === current);
        const value = current?.id ?? (group.search_backend ? UNLISTED : "");
        return (
          <div className="w-60 max-w-full">
            <Select
              label={m["admin_search.groups.select_label"]({ group: group.name })}
              hideLabel
              value={value}
              disabled={choose.isPending}
              onChange={(event) => {
                access.reset();
                choose.mutate({
                  groupId: group.id,
                  modelId: event.target.value === "" ? null : event.target.value,
                });
              }}
            >
              <option value="">{m["admin_search.groups.off"]()}</option>
              {value === UNLISTED && <option value={UNLISTED}>{group.search_backend}</option>}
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
        const chips = others(group).filter((model) => usable(model) || granted.includes(model));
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
                      checked={granted.includes(model)}
                      disabled={access.isPending}
                      onChange={(event) => {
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

  const error = choose.error ?? access.error;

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
      {groups.isPending || models.isPending ? (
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
