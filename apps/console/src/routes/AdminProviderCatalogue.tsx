import { useMemo, useState } from "react";
import { useNavigate } from "react-router";
import {
  Badge,
  Button,
  Card,
  Checkbox,
  Dialog,
  Notice,
  RowActions,
  Spinner,
  Table,
  Textarea,
  useToast,
} from "@llmp/ui";
import type { Column, RowAction } from "@llmp/ui";
import { PageHeader } from "../components/PageHeader";
import { ProvidersTabs } from "../components/ProvidersTabs";
import {
  useCatalogueStatus,
  useDeleteCatalogueEntry,
  useImportCatalogueYaml,
  useProviderCatalogue,
  useReloadCatalogue,
  useValidateCatalogueEntry,
} from "../lib/admin";
import { CHIPS, CODE, FORM, MUTED, PAGE, ROW_ACTIONS } from "../lib/layout";
import type { CatalogueEntry } from "../lib/types";
import { m } from "../paraglide/messages.js";

type Filter = "all" | "custom" | "builtin";

const TAB_BASE =
  "border-b-2 px-3 py-2 text-control font-medium transition-colors cursor-pointer";
const TAB_ON = "border-accent text-ink";
const TAB_OFF = "border-transparent text-ink-muted hover:text-ink";

function isPureBuiltin(entry: CatalogueEntry): boolean {
  return (
    entry.origins.length > 0 &&
    entry.origins.every((origin) => origin.layer === "builtin")
  );
}

function sourceBadge(entry: CatalogueEntry) {
  if (entry.has_console_override && !entry.has_base_layer) {
    return <Badge tone="ok">{m["admin_catalogue.source.custom_ui"]()}</Badge>;
  }
  if (entry.has_console_override && entry.has_base_layer) {
    return <Badge tone="warn">{m["admin_catalogue.source.overridden_ui"]()}</Badge>;
  }
  if (entry.origins.some((o) => o.layer === "override")) {
    return <Badge tone="neutral">{m["admin_catalogue.source.from_file"]()}</Badge>;
  }
  return <Badge tone="neutral">{m["admin_catalogue.source.builtin"]()}</Badge>;
}

export function AdminProviderCatalogue() {
  const navigate = useNavigate();
  const toast = useToast();
  const catalogue = useProviderCatalogue();
  const status = useCatalogueStatus();
  const reload = useReloadCatalogue();
  const remove = useDeleteCatalogueEntry();
  const validate = useValidateCatalogueEntry();
  const importYaml = useImportCatalogueYaml();

  const [filter, setFilter] = useState<Filter>("all");
  const [importOpen, setImportOpen] = useState(false);
  const [yamlText, setYamlText] = useState("");
  const [overwrite, setOverwrite] = useState(false);
  const [validationState, setValidationState] = useState<{
    valid: boolean;
    errors: string[];
    count: number;
  } | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<CatalogueEntry | null>(null);

  const entries = catalogue.data ?? [];
  const customCount = useMemo(
    () =>
      entries.filter((e) => e.has_console_override || !isPureBuiltin(e)).length,
    [entries],
  );
  const builtinCount = useMemo(
    () =>
      entries.filter(
        (e) => e.has_base_layer && !e.has_console_override && isPureBuiltin(e),
      ).length,
    [entries],
  );

  const filtered = useMemo(() => {
    if (filter === "custom") {
      return entries.filter((e) => e.has_console_override || !isPureBuiltin(e));
    }
    if (filter === "builtin") {
      return entries.filter(
        (e) => e.has_base_layer && !e.has_console_override && isPureBuiltin(e),
      );
    }
    return entries;
  }, [entries, filter]);

  const handleReload = () => {
    reload.mutate(undefined, {
      onSuccess: (res) => {
        if (res.file_reload_error) {
          toast.add({ title: res.file_reload_error, type: "danger" });
        } else {
          toast.add({
            title: m["admin_catalogue.toast.reloaded"]({
              entry_count: String(res.entry_count),
              console_count: String(res.console_count),
            }),
            type: "ok",
          });
        }
      },
      onError: (err) => toast.add({ title: err.message, type: "danger" }),
    });
  };

  const handleValidateImport = () => {
    setValidationState(null);
    validate.mutate(
      { yaml: yamlText },
      {
        onSuccess: (res) =>
          setValidationState({
            valid: res.valid,
            errors: res.errors,
            count: res.entries.length,
          }),
        onError: (err) =>
          setValidationState({ valid: false, errors: [err.message], count: 0 }),
      },
    );
  };

  const handleImport = () => {
    importYaml.mutate(
      { yaml: yamlText, overwrite },
      {
        onSuccess: (res) => {
          const total = res.created.length + res.updated.length;
          toast.add({
            title: m["admin_catalogue.toast.imported"]({ count: String(total) }),
            type: "ok",
          });
          setImportOpen(false);
          setYamlText("");
          setValidationState(null);
        },
        onError: (err) =>
          setValidationState({ valid: false, errors: [err.message], count: 0 }),
      },
    );
  };

  const handleConfirmDelete = () => {
    if (!deleteTarget) return;
    remove.mutate(deleteTarget.id, {
      onSuccess: (res) => {
        toast.add({
          title: res.reverted_to_base
            ? m["admin_catalogue.toast.reset"]({ id: res.deleted_id })
            : m["admin_catalogue.toast.deleted"]({ id: res.deleted_id }),
          type: "ok",
        });
        setDeleteTarget(null);
      },
      onError: (err) => toast.add({ title: err.message, type: "danger" }),
    });
  };

  const columns: Column<CatalogueEntry>[] = [
    {
      key: "provider",
      header: m["admin_catalogue.col.provider"](),
      render: (entry) => (
        <div className="flex flex-col gap-0.5">
          <span className="font-medium">{entry.name}</span>
          <span className={`${CODE} text-small text-ink-muted`}>{entry.id}</span>
          {(entry.base_url || entry.base_url_example) && (
            <span className={`${CODE} text-small ${MUTED} truncate max-w-xs`}>
              {entry.base_url ?? entry.base_url_example}
            </span>
          )}
        </div>
      ),
    },
    {
      key: "source",
      header: m["admin_catalogue.col.source"](),
      render: (entry) => sourceBadge(entry),
    },
    {
      key: "details",
      header: m["admin_catalogue.col.details"](),
      hideBelow: "md",
      render: (entry) => (
        <div className={CHIPS}>
          <Badge tone="neutral">{entry.plugin}</Badge>
          {entry.model_list && (
            <Badge tone="neutral">{m["admin_catalogue.badge.model_list"]()}</Badge>
          )}
          {(entry.models_dev_tag || entry.price_file_tag) && (
            <Badge tone="neutral">{m["admin_catalogue.badge.public_prices"]()}</Badge>
          )}
          {entry.thinking_field && (
            <Badge tone="neutral">{`thinking: ${entry.thinking_field}`}</Badge>
          )}
          {entry.price_hints.length > 0 && (
            <Badge tone="neutral">{`${entry.price_hints.length} price hint(s)`}</Badge>
          )}
          {entry.region && <Badge tone="neutral">{entry.region}</Badge>}
          {entry.retention.zero_data_retention === true && (
            <Badge tone="ok">{m["admin_catalogue.badge.zdr"]()}</Badge>
          )}
        </div>
      ),
    },
    {
      key: "actions",
      header: "",
      numeric: true,
      render: (entry) => {
        const actions: RowAction[] = [
          {
            key: "add-provider",
            label: m["admin_catalogue.action.add_provider"](),
            onSelect: () =>
              navigate(`/admin/providers?add=${encodeURIComponent(entry.id)}`),
          },
        ];
        if (entry.has_console_override) {
          actions.push({
            key: "delete",
            label: entry.has_base_layer
              ? m["admin_catalogue.action.reset"]()
              : m["admin_catalogue.action.delete"](),
            destructive: true,
            onSelect: () => setDeleteTarget(entry),
          });
        }
        return (
          <div className={ROW_ACTIONS}>
            <Button
              variant="secondary"
              size="sm"
              onClick={() =>
                navigate(
                  `/admin/providers/catalogue/edit/${encodeURIComponent(entry.id)}`,
                )
              }
            >
              {entry.has_console_override
                ? m["admin_catalogue.action.edit"]()
                : m["admin_catalogue.action.override"]()}
            </Button>
            <RowActions label={entry.name} actions={actions} />
          </div>
        );
      },
    },
  ];

  return (
    <div className={PAGE}>
      <PageHeader
        title={m["admin_catalogue.title"]()}
        subtitle={m["admin_catalogue.subtitle"]()}
        actions={
          <div className="flex flex-wrap gap-2">
            <Button
              variant="secondary"
              onClick={handleReload}
              disabled={reload.isPending}
            >
              {m["admin_catalogue.action.reload"]()}
            </Button>
            <Button
              variant="secondary"
              onClick={() => {
                setValidationState(null);
                setImportOpen(true);
              }}
            >
              {m["admin_catalogue.action.import_yaml"]()}
            </Button>
            <Button
              onClick={() => navigate("/admin/providers/catalogue/new")}
            >
              {m["admin_catalogue.action.add_custom"]()}
            </Button>
          </div>
        }
      />

      <ProvidersTabs tab="catalogue" />

      {status.data?.file_reload_error && (
        <Notice tone="danger" title={m["admin_catalogue.error.reload_title"]()}>
          {status.data.file_reload_error}
        </Notice>
      )}
      {status.data && status.data.bad_rows.length > 0 && (
        <Notice tone="warn" title={m["admin_catalogue.error.bad_rows_title"]()}>
          {status.data.bad_rows.join("\n")}
        </Notice>
      )}

      <Card>
        <div className="mb-3 flex border-b border-line">
          <button
            type="button"
            className={`${TAB_BASE} ${filter === "all" ? TAB_ON : TAB_OFF}`}
            onClick={() => setFilter("all")}
          >
            {`${m["admin_catalogue.filter.all"]()} (${entries.length})`}
          </button>
          <button
            type="button"
            className={`${TAB_BASE} ${filter === "custom" ? TAB_ON : TAB_OFF}`}
            onClick={() => setFilter("custom")}
          >
            {`${m["admin_catalogue.filter.custom"]()} (${customCount})`}
          </button>
          <button
            type="button"
            className={`${TAB_BASE} ${filter === "builtin" ? TAB_ON : TAB_OFF}`}
            onClick={() => setFilter("builtin")}
          >
            {`${m["admin_catalogue.filter.builtin"]()} (${builtinCount})`}
          </button>
        </div>

        {catalogue.isLoading ? (
          <div className="flex justify-center py-8">
            <Spinner />
          </div>
        ) : (
          <Table
            columns={columns}
            rows={filtered}
            rowKey={(e) => e.id}
            empty={m["admin_catalogue.empty"]()}
          />
        )}
      </Card>

      <Dialog
        open={importOpen}
        onClose={() => setImportOpen(false)}
        title={m["admin_catalogue.import.title"]()}
      >
        <div className={FORM}>
          <p className={`text-small ${MUTED}`}>
            {m["admin_catalogue.import.description"]()}
          </p>
          <input
            type="file"
            accept=".yaml,.yml"
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (!file) return;
              void file.text().then((text) => {
                setYamlText(text);
                setValidationState(null);
              });
            }}
          />
          <Textarea
            label={m["admin_catalogue.editor.yaml_card"]()}
            rows={14}
            className="font-mono text-small"
            value={yamlText}
            onChange={(e) => {
              setYamlText(e.target.value);
              setValidationState(null);
            }}
            placeholder={"providers:\n  - id: my-provider\n    name: My Provider\n    plugin: generic\n    base_url: https://api.example.com/v1"}
          />
          <Checkbox
            checked={overwrite}
            onChange={(e) => setOverwrite(e.target.checked)}
            label={m["admin_catalogue.import.overwrite"]()}
          />
          {validationState && (
            <Notice tone={validationState.valid ? "info" : "danger"}>
              {validationState.valid
                ? m["admin_catalogue.import.valid_summary"]({
                    count: String(validationState.count),
                  })
                : validationState.errors.join("\n")}
            </Notice>
          )}
          <div className={ROW_ACTIONS}>
            <Button
              variant="secondary"
              onClick={handleValidateImport}
              disabled={!yamlText.trim() || validate.isPending}
            >
              {m["admin_catalogue.action.validate"]()}
            </Button>
            <Button
              onClick={handleImport}
              disabled={!yamlText.trim() || importYaml.isPending}
            >
              {m["admin_catalogue.action.import"]()}
            </Button>
          </div>
        </div>
      </Dialog>

      <Dialog
        open={deleteTarget !== null}
        onClose={() => setDeleteTarget(null)}
        title={
          deleteTarget?.has_base_layer
            ? m["admin_catalogue.action.reset"]()
            : m["admin_catalogue.action.delete"]()
        }
      >
        <div className={FORM}>
          <p className={`text-control ${MUTED}`}>
            {deleteTarget?.has_base_layer
              ? m["admin_catalogue.delete.reset_body"]({ id: deleteTarget.id })
              : m["admin_catalogue.delete.delete_body"]({
                  id: deleteTarget?.id ?? "",
                })}
          </p>
          <div className={ROW_ACTIONS}>
            <Button variant="secondary" onClick={() => setDeleteTarget(null)}>
              {m["admin_catalogue.action.cancel"]()}
            </Button>
            <Button
              variant="danger"
              onClick={handleConfirmDelete}
              disabled={remove.isPending}
            >
              {deleteTarget?.has_base_layer
                ? m["admin_catalogue.action.reset"]()
                : m["admin_catalogue.action.delete"]()}
            </Button>
          </div>
        </div>
      </Dialog>
    </div>
  );
}
