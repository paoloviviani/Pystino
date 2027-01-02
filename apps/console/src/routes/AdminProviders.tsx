import {
  Badge,
  Button,
  Card,
  Checkbox,
  Dialog,
  Input,
  Notice,
  Select,
  Spinner,
  SummaryStrip,
  Table,
  RowActions,
} from "@llmp/ui";
import type { Column } from "@llmp/ui";
import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router";
import {
  useCreateProvider,
  useDeleteProvider,
  useProviderCatalogue,
  useProviderPlugins,
  useProviders,
  useMarkProviderHealthy,
  useTestProvider,
  useUpdateProvider,
} from "../lib/admin";
import type {
  AdminProvider,
  ProviderPlugin,
  ProviderTestResult,
} from "../lib/types";
import { Message } from "../components/Message";
import { PageHeader } from "../components/PageHeader";
import { ProvidersTabs } from "../components/ProvidersTabs";
import { PriceRefreshDialog } from "../components/PriceRefreshDialog";
import {
  CHIPS,
  CLAMP,
  CODE,
  FINGERPRINT,
  MUTED,
  NOWRAP,
  PAGE,
  ROW_ACTIONS,
  shortHint,
} from "../lib/layout";
import { byokErrorText } from "../lib/byokErrors";
import { useScopeName } from "../lib/scope";
import { useOptionalToast } from "../lib/toast";
import { formatDateTime, formatNumber } from "../lib/format";
import { m } from "../paraglide/messages.js";

/**
 * The providers screen, for either audience (lib/scope.ts): the deployment's
 * for an administrator, and a user's own private ones where the surrounding
 * route has set the scope to "me". Same list, same form; only the endpoints
 * and the wording differ.
 */
export function AdminProviders() {
  const mine = useScopeName() === "me";
  const providers = useProviders();
  const plugins = useProviderPlugins();
  const update = useUpdateProvider();
  const remove = useDeleteProvider();
  const test = useTestProvider();
  const markHealthy = useMarkProviderHealthy();
  const toast = useOptionalToast();

  const [searchParams, setSearchParams] = useSearchParams();
  const addCatalogueId = mine ? null : searchParams.get("add");
  const [creating, setCreating] = useState(Boolean(addCatalogueId));
  const [editing, setEditing] = useState<AdminProvider | null>(null);
  const [refreshing, setRefreshing] = useState<AdminProvider | null>(null);
  const [results, setResults] = useState<Record<string, ProviderTestResult>>(
    {},
  );

  // Search backends are a different concept and have their own screen
  // (ADR 0071): they answer /v1/search, are metered as counts, and were
  // presented here in the vocabulary of inference providers — which is how
  // the confusion started.
  const items = (providers.data?.items ?? []).filter(
    (p) => p.kind !== "search",
  );

  const runTest = (provider: AdminProvider) => {
    test.mutate(provider.id, {
      onSuccess: (result) => {
        setResults((current) => ({ ...current, [provider.id]: result }));
        // The row's badge keeps the result on the record; the toast only marks
        // the round trip itself, the same acknowledgment the other writes give.
        toast?.add({
          title: result.ok
            ? m["admin_providers.toast.reachable"]()
            : m["admin_providers.toast.unreachable"](),
          type: result.ok ? "success" : "error",
        });
      },
      onError: () =>
        toast?.add({
          title: m["admin_providers.toast.test_failed"](),
          type: "error",
        }),
    });
  };

  const columns: Column<AdminProvider>[] = [
    {
      key: "name",
      header: m["admin_providers.column.provider"](),
      render: (provider) => (
        <>
          <div>{provider.name}</div>
          <div
            className={`${MUTED} ${CODE} ${CLAMP}`}
            title={provider.base_url}
          >
            {provider.base_url}
          </div>
          {/* The row keeps the endpoint it was created with; the catalogue may
              have moved on. Say so and offer the one-click fix, never rewrite
              it silently. */}
          {endpointDiffers(provider) && (
            <div className={CHIPS}>
              <Badge tone="warn">
                {m["admin_providers.badge.endpoint_differs"]()}
              </Badge>
              <Button
                variant="secondary"
                title={provider.catalogue?.base_url ?? ""}
                disabled={
                  update.isPending && update.variables?.id === provider.id
                }
                onClick={() =>
                  update.mutate(
                    {
                      id: provider.id,
                      base_url: provider.catalogue?.base_url ?? "",
                    },
                    {
                      onSuccess: () =>
                        toast?.add({
                          title: m["admin_providers.toast.updated"](),
                          type: "success",
                        }),
                      onError: () =>
                        toast?.add({
                          title: m["admin_providers.toast.update_failed"](),
                          type: "error",
                        }),
                    },
                  )
                }
              >
                {m["admin_providers.action.use_catalogue_endpoint"]()}
              </Button>
            </div>
          )}
          {provider.description && (
            <div className={`${MUTED} ${CLAMP}`} title={provider.description}>
              {provider.description}
            </div>
          )}
        </>
      ),
    },
    {
      key: "type",
      hideBelow: "md",
      header: m["admin_providers.column.type"](),
      render: (provider) => (
        <>
          {/* Badges share the type's line, and wrap under it when there is no
              room. The label, not the internal name: the operator chose
              "Cortecs (router)" and should see that back. */}
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
            <span className={NOWRAP}>
              {pluginLabel(plugins.data, provider.plugin)}
            </span>
            {provider.kind === "router" && (
              <Badge>{m["admin_providers.badge.router"]()}</Badge>
            )}
            {provider.billing_mode === "provider_reported" && (
              <Badge>
                {m["admin_providers.badge.bills_from_provider"]()}
              </Badge>
            )}
            {/* A named plugin that disagrees with the stored kind is a
                configuration to point at, not a silent inconsistency. */}
            {provider.plugin_kind !== null &&
              provider.plugin_kind !== provider.kind && (
                <Badge tone="danger">
                  {m["admin_providers.badge.kind_mismatch"]()}
                </Badge>
              )}
            {/* What the catalogue says about where it runs and what it keeps.
                Unknown stays unmarked: absence is not a "no". */}
            {provider.catalogue?.region && (
              <Badge tone="neutral">
                {m["admin_providers.badge.region"]({
                  region: regionLabel(provider.catalogue.region),
                })}
              </Badge>
            )}
            {provider.catalogue?.retention.zero_data_retention === true && (
              <Badge tone="ok">
                {m["admin_providers.badge.zero_retention"]()}
              </Badge>
            )}
            {provider.catalogue_missing && (
              <Badge tone="warn">
                {m["admin_providers.badge.catalogue_missing"]()}
              </Badge>
            )}
            {provider.out_of_credit_at && (
              <span
                title={m["provider_credit.since"]({
                  time: formatDateTime(provider.out_of_credit_at),
                })}
              >
                <Badge tone="danger">{m["provider_credit.badge"]()}</Badge>
              </span>
            )}
            {/* Unpriced models reserve nothing, so no cost ceiling trips. */}
            {provider.unpriced_model_count > 0 && (
              <Badge tone="warn">
                {m["admin_providers.badge.unpriced"]({
                  count: provider.unpriced_model_count,
                })}
              </Badge>
            )}
          </div>
        </>
      ),
    },
    {
      key: "credential",
      hideBelow: "lg",
      header: m["admin_providers.column.api_key"](),
      render: (provider) =>
        provider.has_api_key ? (
          // Only ever a hint: the key itself is write-only and never leaves the
          // gateway (ADR 0027).
          <span
            className={`${CODE} ${FINGERPRINT}`}
            title={provider.api_key_hint ?? undefined}
          >
            {shortHint(provider.api_key_hint)}
          </span>
        ) : (
          <span className={MUTED}>{m["admin_providers.no_key"]()}</span>
        ),
    },
    {
      key: "models",
      hideBelow: "sm",
      header: m["admin_providers.column.models"](),
      numeric: true,
      render: (provider) => formatNumber(provider.model_count),
    },
    {
      key: "status",
      header: m["admin_providers.column.status"](),
      render: (provider) => (
        <div className={CHIPS}>
          {provider.is_active ? (
            <Badge tone="ok">{m["admin_providers.badge.active"]()}</Badge>
          ) : (
            <Badge>{m["admin_providers.badge.inactive"]()}</Badge>
          )}
          <TestBadge result={results[provider.id]} />
        </div>
      ),
    },
    {
      key: "actions",
      header: "",
      render: (provider) => (
        <div className={ROW_ACTIONS}>
          <Button variant="secondary" onClick={() => setEditing(provider)}>
            {m["admin_providers.action.edit"]()}
          </Button>
          <RowActions
            label={m["table.row_actions"]({ name: provider.name })}
            actions={[
              {
                key: "test",
                label: m["admin_providers.action.test"](),
                onSelect: () => runTest(provider),
                disabled: test.isPending && test.variables === provider.id,
              },
              // Prices come from the provider's own catalogue; a user's private
              // provider has no administrator action to take.
              ...(mine
                ? []
                : [
                    {
                      key: "refresh_prices",
                      label: m["price_refresh.action"](),
                      onSelect: () => setRefreshing(provider),
                      disabled: provider.model_count === 0,
                    },
                  ]),
              ...(provider.out_of_credit_at
                ? [
                    {
                      key: "mark_healthy",
                      label: m["admin_providers.action.mark_healthy"](),
                      onSelect: () =>
                        markHealthy.mutate(provider.id, {
                          onSuccess: () =>
                            toast?.add({
                              title: m["admin_providers.toast.marked_healthy"](),
                              type: "success",
                            }),
                          onError: () =>
                            toast?.add({
                              title: m["admin_providers.toast.update_failed"](),
                              type: "error",
                            }),
                        }),
                      disabled:
                        markHealthy.isPending &&
                        markHealthy.variables === provider.id,
                    },
                  ]
                : []),
              {
                key: "toggle",
                label: provider.is_active
                  ? m["admin_providers.action.deactivate"]()
                  : m["admin_providers.action.activate"](),
                onSelect: () =>
                  update.mutate(
                    { id: provider.id, is_active: !provider.is_active },
                    {
                      onSuccess: () =>
                        toast?.add({
                          title: m["admin_providers.toast.updated"](),
                          type: "success",
                        }),
                      onError: () =>
                        toast?.add({
                          title: m["admin_providers.toast.update_failed"](),
                          type: "error",
                        }),
                    },
                  ),
                disabled:
                  update.isPending && update.variables?.id === provider.id,
              },
              {
                key: "delete",
                label: m["admin_providers.action.delete"](),
                onSelect: () =>
                  remove.mutate(provider.id, {
                    onSuccess: () =>
                      toast?.add({
                        title: m["admin_providers.toast.deleted"](),
                        type: "success",
                      }),
                    onError: () =>
                      toast?.add({
                        title: m["admin_providers.toast.delete_failed"](),
                        type: "error",
                      }),
                  }),
                destructive: true,
                hint:
                  provider.kind === "internal" || provider.plugin === "extractor"
                    ? m["admin_providers.delete.builtin_hint"]()
                    : undefined,
                disabled:
                  provider.kind === "internal" ||
                  provider.plugin === "extractor" ||
                  (remove.isPending && remove.variables === provider.id),
              },
            ]}
          />
        </div>
      ),
    },
  ];

  const failures = Object.entries(results).filter(([, result]) => !result.ok);

  return (
    <div className={PAGE}>
      <PageHeader
        level={mine ? "section" : "page"}
        title={mine ? m["byok_providers.title"]() : m["admin_providers.title"]()}
        subtitle={mine ? m["byok_providers.subtitle"]() : m["admin_providers.subtitle"]()}
        actions={
          <Button variant="primary" onClick={() => setCreating(true)}>
            {m["admin_providers.add"]()}
          </Button>
        }
      />

      {!mine && <ProvidersTabs tab="providers" />}

      {remove.error ? (
        <Notice tone="danger" title={m["admin_providers.delete_error.title"]()}>
          {/* i18n: server text — the API's own error message. */}
          {byokErrorText(remove.error, m["admin_providers.unknown_error"]())}
        </Notice>
      ) : null}

      {failures.map(([id, result]) => {
        const provider = providers.data?.items.find((entry) => entry.id === id);
        return (
          <Notice
            key={id}
            tone="warn"
            title={m["admin_providers.unreachable_title"]({
              // i18n: server text — the provider's own name.
              provider:
                provider?.name ?? m["admin_providers.provider_fallback"](),
            })}
          >
            {/* i18n: server text — the test result's own detail. */}
            {result.detail}
          </Notice>
        );
      })}

      <Card flush>
        {providers.isPending ? (
          <Spinner label={m["admin_providers.loading"]()} />
        ) : providers.error ? (
          <Notice tone="danger" title={m["admin_providers.load_error.title"]()}>
            {/* i18n: server text — the API's own error message. */}
            {byokErrorText(providers.error, m["admin_providers.unknown_error"]())}
          </Notice>
        ) : (
          <>
            <div className="px-5 py-3">
              <SummaryStrip
                headline={m["admin_providers.count"]({ count: items.length })}
                detail={providerState(items)}
                attention={unpricedState(items)}
              />
            </div>
            <Table
              stack
              columns={columns}
              rows={items}
              rowKey={(provider) => provider.id}
              empty={m["admin_providers.empty"]()}
              caption={m["admin_providers.caption"]()}
            />
          </>
        )}
      </Card>

      {refreshing && (
        <PriceRefreshDialog
          providerId={refreshing.id}
          providerName={refreshing.name}
          onClose={() => setRefreshing(null)}
        />
      )}
      <ProviderDialog
        open={creating}
        provider={null}
        initialCatalogueId={addCatalogueId}
        pluginFilter={isLlmProviderPlugin}
        onClose={() => {
          setCreating(false);
          if (addCatalogueId) {
            const next = new URLSearchParams(searchParams);
            next.delete("add");
            setSearchParams(next, { replace: true });
          }
        }}
      />
      <ProviderDialog
        open={editing !== null}
        provider={editing}
        pluginFilter={isLlmProviderPlugin}
        onClose={() => setEditing(null)}
      />
    </div>
  );
}

/** The provider's stored endpoint is not the one its catalogue entry now names. */
function endpointDiffers(provider: AdminProvider): boolean {
  const wanted = provider.catalogue?.base_url;
  if (!wanted) return false;
  return wanted.replace(/\/+$/, "") !== provider.base_url.replace(/\/+$/, "");
}

/** The how-to for adding a provider the list does not have. */
const PROVIDER_FILE_DOCS_URL =
  "https://paoloviviani.github.io/Pystino/add-provider-file/";

/** An upstream id typed into the prefix preview: any real one would do. */
const PREFIX_SAMPLE = "faster-whisper-small";

/**
 * A region tag as words. ``various`` (a router) and ``not-published`` are
 * statements about what is known, not places; every other tag is shown as the
 * file wrote it, so an operator's own tags read back unchanged.
 */
function regionLabel(region: string | null): string {
  if (region === null) return m["admin_providers.catalogue.unknown"]();
  if (region === "various") return m["admin_providers.catalogue.various"]();
  if (region === "not-published")
    return m["admin_providers.catalogue.not_published"]();
  if (region === "global") return m["admin_providers.catalogue.global"]();
  return region;
}

function TestBadge({ result }: { result: ProviderTestResult | undefined }) {
  if (!result) return null;
  if (!result.ok)
    return <Badge tone="danger">{m["admin_providers.test.failed"]()}</Badge>;
  const parts = [
    m["admin_providers.test.models"]({ count: result.model_count ?? 0 }),
  ];
  if (result.latency_ms) {
    parts.push(
      m["admin_providers.test.latency"]({ latency: result.latency_ms }),
    );
  }
  return <Badge tone="ok">{parts.join(" · ")}</Badge>;
}

/**
 * The strip's state line, drawn from the same facts the rows badge: how many
 * are switched off, and how many models across them have no price (which is
 * what "reserves nothing" looks like from this screen).
 */
function providerState(items: AdminProvider[]): string {
  if (items.length === 0) return m["admin_providers.state.empty"]();
  const off = items.filter((provider) => !provider.is_active).length;
  return off === 0
    ? m["admin_providers.state.all_active"]()
    : m["admin_providers.state.deactivated"]({ count: off });
}

/** The one part of the summary that needs attention: models with no price. */
function unpricedState(items: AdminProvider[]): string | undefined {
  const unpriced = items.reduce((sum, provider) => sum + provider.unpriced_model_count, 0);
  return unpriced > 0 ? m["admin_providers.state.unpriced"]({ count: unpriced }) : undefined;
}

/** A provider type's human label, falling back to its name if it is not installed. */
function pluginLabel(
  plugins: ProviderPlugin[] | undefined,
  name: string | null,
): string {
  const match = (plugins ?? []).find((entry) =>
    name === null ? entry.is_default : entry.name === name,
  );
  // i18n: server text — a plugin's own label, or the plugin's name.
  return match?.label ?? name ?? m["admin_providers.plugin.default_label"]();
}

/**
 * The API protocol a provider plugin speaks, as the gateway's plugin listing
 * says. Only two exist: Anthropic's and the OpenAI-compatible one; every other
 * plugin (cortecs, mistral, ...) is a set of vendor quirks on top of the OpenAI
 * protocol. An unknown name reads as OpenAI-compatible.
 */
function protocolOf(
  plugins: ProviderPlugin[] | undefined,
  pluginName: string | null | undefined,
): "anthropic" | "openai" {
  const match = (plugins ?? []).find(
    (entry) => entry.name === pluginName || (!pluginName && entry.is_default),
  );
  return match?.protocol ?? "openai";
}

/** The default type's name, whose value in the selector is the empty string. */
function defaultPluginName(plugins: ProviderPlugin[] | undefined): string {
  return plugins?.find((entry) => entry.is_default)?.name ?? "generic";
}

/**
 * The kinds the Providers screen owns: inference providers and routers.
 *
 * Search backends live on the Search screen (ADR 0071) and the extractor is
 * the deployment's own plumbing — the ProviderPlugin doc comment says it
 * never belongs in an LLM-provider picker, mirroring the AdminModels
 * treatment. Kept at the call site rather than in the shared dialog because
 * the dialog is kind-agnostic by design: each screen owns its kinds, and the
 * search screen passes the opposite rule.
 */
function isLlmProviderPlugin(plugin: ProviderPlugin): boolean {
  return plugin.kind === "provider" || plugin.kind === "router";
}

/**
 * Create and edit share a dialog, because the fields are the same and the only
 * real difference is what happens to the API key.
 *
 * On edit the key field starts empty and an empty field means "leave it alone" —
 * matching the API's three-way convention. Pre-filling it with the hint would be
 * worse than useless: saving would then store the mask as the credential.
 */
export function ProviderDialog({
  open,
  provider,
  onClose,
  pluginFilter,
  initialCatalogueId,
}: {
  open: boolean;
  provider: AdminProvider | null;
  onClose: () => void;
  /** A screen that owns one kind of provider offers only those types — the
   * search screen is not a place to create an inference provider. */
  pluginFilter?: (plugin: ProviderPlugin) => boolean;
  /** Preselects a catalogue entry when opening the dialog via `?add=<id>`. */
  initialCatalogueId?: string | null;
}) {
  const create = useCreateProvider();
  const update = useUpdateProvider();
  const toast = useOptionalToast();
  // A user's own providers (lib/scope.ts): they cannot add files to the server.
  const mine = useScopeName() === "me";
  const editing = provider !== null;

  const [name, setName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [description, setDescription] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [clearKey, setClearKey] = useState(false);
  // The provider *type*. Read from the API rather than hardcoded, so installing
  // a plugin makes it selectable without a console release (ADR 0032).
  const allPlugins = useProviderPlugins();
  // The filtered list, plus the row's own type when editing: a provider whose
  // plugin the filter would hide (the extractor row opened here) must keep
  // its Type selectable rather than blanking it. Creation needs no such
  // exception — there is no current value to preserve.
  const plugins = pluginFilter
    ? {
        ...allPlugins,
        data: allPlugins.data?.filter(
          (entry) =>
            pluginFilter(entry) ||
            (editing &&
              (provider?.plugin === entry.name ||
                (provider?.plugin == null && entry.is_default))),
        ),
      }
    : allPlugins;
  const [plugin, setPlugin] = useState<string>("");
  const [billingMode, setBillingMode] = useState<
    "own_prices" | "provider_reported"
  >("own_prices");
  const [billingChosen, setBillingChosen] = useState(false);
  const [prefix, setPrefix] = useState("");
  // The catalogue entry this row is an instance of ("" for none). Linking copies
  // nothing into the row: on create it pre-fills the fields below, which stay
  // the operator's to change; on edit it only sets the link.
  const catalogue = useProviderCatalogue();
  const [catalogueId, setCatalogueId] = useState("");
  // Keyed remount: without this the fields keep the previous provider's values
  // when a different row is opened.
  const [loadedFor, setLoadedFor] = useState<string | null>(null);

  if (open && loadedFor !== (provider?.id ?? "new")) {
    setLoadedFor(provider?.id ?? "new");
    setName(provider?.name ?? "");
    setBaseUrl(provider?.base_url ?? "");
    setDescription(provider?.description ?? "");
    setApiKey("");
    setClearKey(false);
    setPlugin(provider?.plugin ?? "");
    setBillingMode(provider?.billing_mode ?? "own_prices");
    setBillingChosen(false);
    setPrefix(provider?.prefix ?? "");
    setCatalogueId(provider?.catalogue_id ?? initialCatalogueId ?? "");
  }

  const chosen = (plugins.data ?? []).find(
    (entry) => entry.name === (plugin || defaultPluginName(plugins.data)),
  );
  // Only the modes this type can support, so the form cannot offer a
  // configuration the API would refuse.
  const modes = chosen?.billing_modes ?? ["own_prices"];
  // A new provider of a type whose counterparty's charge *is* the cost (another
  // Pystino) starts on pass-through billing until the operator chooses.
  const startMode =
    !editing && !billingChosen ? chosen?.default_billing_mode : undefined;
  const effectiveMode =
    startMode !== undefined && modes.includes(startMode)
      ? startMode
      : modes.includes(billingMode)
        ? billingMode
        : "own_prices";

  // Entries this screen owns: those whose plugin the screen's filter accepts, so
  // the search screen's dialog is not offered inference providers.
  const offered = (catalogue.data ?? []).filter((entry) => {
    const type = (allPlugins.data ?? []).find((p) => p.name === entry.plugin);
    return type !== undefined && (pluginFilter ? pluginFilter(type) : true);
  });
  // One selector, "Provider": a catalogue entry (which fixes its plugin, and so
  // its protocol), or one of two generic options, one per API protocol. Only
  // two protocols exist; every other plugin is a vendor's quirks on top of the
  // OpenAI one and belongs to its catalogue entry. A row whose plugin is not an
  // LLM provider (the extractor) keeps the plain Type select it had.
  const llmForm = chosen === undefined || isLlmProviderPlugin(chosen);
  const hasAnthropic = (plugins.data ?? []).some(
    (entry) => entry.name === "anthropic",
  );
  const entryById = (id: string) =>
    offered.find((candidate) => candidate.id === id);
  // A legacy row has a vendor plugin set by hand and no entry: show the one
  // entry that speaks for that plugin, if there is exactly one, without writing
  // catalogue_id; otherwise a disabled option that keeps the stored plugin.
  const pluginEntries = offered.filter((entry) => entry.plugin === plugin);
  const isVendorPlugin =
    plugin !== "" && plugin !== "anthropic" && !chosen?.is_default;
  let selection: string;
  if (catalogueId !== "" && entryById(catalogueId))
    selection = `c:${catalogueId}`;
  else if (plugin === "anthropic") selection = "g:anthropic";
  else if (!isVendorPlugin) selection = "g:openai";
  else if (pluginEntries.length === 1 && pluginEntries[0])
    selection = `c:${pluginEntries[0].id}`;
  else selection = "legacy";
  const selectedEntry = selection.startsWith("c:")
    ? entryById(selection.slice(2))
    : undefined;
  const protocolLabel = (name: string | null | undefined) =>
    protocolOf(allPlugins.data, name) === "anthropic"
      ? m["admin_providers.type.anthropic"]()
      : m["admin_providers.type.openai"]();
  // Split by what the type is, from the API's own flag: a self-hosted type has
  // no price list, so its models are free to the gateway.
  const isOwnServer = (entry: { plugin: string }) =>
    (allPlugins.data ?? []).find((p) => p.name === entry.plugin)?.self_hosted ===
    true;
  // Entries that exist only in the operator's files, so what they just added is
  // easy to find. A file that overrides a built-in entry has mixed origins and
  // leaves it where it was. Not for users, whose files these are not.
  const isFromFiles = (entry: (typeof offered)[number]) =>
    !mine &&
    entry.origins.length > 0 &&
    entry.origins.every((origin) => origin.layer === "override" || origin.layer === "console");
  const fromFiles = offered.filter(isFromFiles);
  const listed = offered.filter((entry) => !isFromFiles(entry));
  const ownServer = listed.filter(isOwnServer);
  const hosted = listed.filter((entry) => !isOwnServer(entry));
  // Shown under the two generic types, where somebody whose service is not in
  // the list ends up.
  const fileDocs = mine ? null : (
    <span className="block">
      <Link
        to="/admin/providers/catalogue/new"
        className="underline font-medium"
      >
        {m["admin_catalogue.action.define_in_catalogue"]()}
      </Link>
      {" · "}
      <Message
        message={m["admin_providers.field.file_hint"]}
        markup={{
          link: (children) => (
            <a
              href={PROVIDER_FILE_DOCS_URL}
              target="_blank"
              rel="noreferrer noopener"
              className="underline"
            >
              {children}
            </a>
          ),
        }}
      />
    </span>
  );
  const providerHint = (() => {
    if (selectedEntry) {
      const type = (allPlugins.data ?? []).find(
        (p) => p.name === selectedEntry.plugin,
      );
      const vendor = type && !type.is_default && type.name !== "anthropic";
      // i18n: server text — the plugin's own label.
      return vendor
        ? m["admin_providers.type.customisations"]({
            protocol: protocolLabel(selectedEntry.plugin),
            plugin: type.label,
          })
        : protocolLabel(selectedEntry.plugin);
    }
    if (selection === "legacy") {
      return m["admin_providers.field.provider_hint_legacy"]({
        plugin: pluginLabel(plugins.data, plugin),
      });
    }
    // The generic type bills from configured prices, so a server the
    // administrator runs is better served by its own type; say so where the
    // choice is made rather than after an import asks for prices.
    if (selection === "g:openai" && chosen) {
      // i18n: server text — the plugin's own description, then ours.
      return (
        <>
          {chosen.description} {m["admin_providers.field.generic_hint"]()}
          {fileDocs}
        </>
      );
    }
    if (selection === "g:anthropic" && chosen) {
      // i18n: server text — the plugin's own description.
      return (
        <>
          {chosen.description}
          {fileDocs}
        </>
      );
    }
    // i18n: server text — the plugin's own description.
    return chosen ? chosen.description : m["admin_providers.field.type_hint"]();
  })();

  // Choosing a type is choosing its endpoint, when the type has one worth
  // knowing: pre-fill it, so creating a Cortecs provider is typing a name and a
  // key. A URL that is not some plugin's default is the operator's own — a
  // private gateway, a proxy — and is never clobbered; one that is was put
  // there by this same rule and follows the type.
  const followTypeEndpoint = (next: string) => {
    const byName = (name: string) =>
      (plugins.data ?? []).find(
        (entry) => entry.name === name || (name === "" && entry.is_default),
      );
    const previous = byName(plugin || defaultPluginName(plugins.data));
    const upcoming = byName(next || defaultPluginName(plugins.data));
    if (
      upcoming?.default_base_url &&
      (baseUrl.trim() === "" ||
        baseUrl.trim() === (previous?.default_base_url ?? ""))
    ) {
      setBaseUrl(upcoming.default_base_url);
    }
  };
  const chooseProvider = (value: string) => {
    if (value.startsWith("c:")) {
      const entry = entryById(value.slice(2));
      if (!entry) return;
      setCatalogueId(entry.id);
      const known = (plugins.data ?? []).find((p) => p.name === entry.plugin);
      setPlugin(known?.is_default ? "" : entry.plugin);
      // Pre-fill on create only; an existing row's fields are its own.
      if (!editing) {
        if (entry.base_url) setBaseUrl(entry.base_url);
        setPrefix(entry.prefix);
        if (!name.trim()) setName(entry.id);
      }
    } else if (value === "g:openai" || value === "g:anthropic") {
      const next = value === "g:anthropic" ? "anthropic" : "";
      setCatalogueId("");
      followTypeEndpoint(next);
      setPlugin(next);
    }
  };
  const [prefilledCatalogueId, setPrefilledCatalogueId] = useState<string | null>(null);
  useEffect(() => {
    if (!open || editing || !initialCatalogueId) {
      if (prefilledCatalogueId !== null) setPrefilledCatalogueId(null);
      return;
    }
    if (prefilledCatalogueId === initialCatalogueId) return;
    if (!catalogue.data || !plugins.data) return;
    const entry = entryById(initialCatalogueId);
    if (!entry) return;
    chooseProvider(`c:${entry.id}`);
    setPrefilledCatalogueId(initialCatalogueId);
  });

  const pending = create.isPending || update.isPending;
  const error = create.error ?? update.error;

  const submit = () => {
    if (editing && provider) {
      update.mutate(
        {
          id: provider.id,
          name,
          base_url: baseUrl,
          description: description || null,
          plugin: plugin || null,
          // Taken from the plugin rather than asked for separately: whether the
          // serving endpoint is chosen per request is a property of the
          // counterparty, not an opinion an operator should have to hold.
          kind: chosen?.kind ?? "provider",
          billing_mode: effectiveMode,
          prefix,
          // Only when it changed, so saving something else never rewrites the link.
          ...(catalogueId !== (provider.catalogue_id ?? "")
            ? { catalogue_id: catalogueId }
            : {}),
          // Three ways, deliberately: a typed key replaces, the explicit clear
          // removes, and neither leaves the stored credential untouched.
          ...(apiKey ? { api_key: apiKey } : clearKey ? { api_key: "" } : {}),
        },
        {
          onSuccess: () => {
            toast?.add({ title: "Provider updated", type: "success" });
            onClose();
          },
          onError: () =>
            toast?.add({
              title: m["admin_providers.toast.update_failed"](),
              type: "error",
            }),
        },
      );
    } else {
      create.mutate(
        {
          name,
          base_url: baseUrl,
          description: description || null,
          plugin: plugin || null,
          kind: chosen?.kind ?? "provider",
          billing_mode: effectiveMode,
          prefix,
          ...(catalogueId ? { catalogue_id: catalogueId } : {}),
          ...(apiKey ? { api_key: apiKey } : {}),
        },
        {
          onSuccess: () => {
            toast?.add({
              title: m["admin_providers.toast.created"](),
              type: "success",
            });
            onClose();
          },
          onError: () =>
            toast?.add({
              title: m["admin_providers.toast.create_failed"](),
              type: "error",
            }),
        },
      );
    }
  };

  return (
    <Dialog
      open={open}
      title={
        editing
          ? m["admin_providers.dialog.edit_title"]({
              provider: provider?.name ?? "",
            })
          : m["admin_providers.dialog.new_title"]()
      }
      onClose={onClose}
      footer={
        <>
          <Button onClick={onClose}>
            {m["admin_providers.dialog.cancel"]()}
          </Button>
          <Button
            variant="primary"
            busy={pending}
            // An empty endpoint is fine when the type supplies one — the API
            // applies the plugin's default — and refused otherwise.
            disabled={
              !name.trim() || (!baseUrl.trim() && !chosen?.default_base_url)
            }
            onClick={submit}
          >
            {editing
              ? m["admin_providers.dialog.save"]()
              : m["admin_providers.dialog.add"]()}
          </Button>
        </>
      }
    >
      {/* One column with a gap, so a field's hint is not run into the next
          field's label (the dialog's body adds none of its own). */}
      <div className="flex flex-col gap-4">
      {error ? (
        <Notice tone="danger">
          {/* i18n: server text — the API's own error message. */}
          {byokErrorText(error, m["admin_providers.unknown_error"]())}
        </Notice>
      ) : null}

      <Input
        label={m["admin_providers.field.name"]()}
        value={name}
        onChange={(event) => setName(event.target.value)}
        placeholder={m["admin_providers.field.name_placeholder"]()}
        hint={
          editing
            ? m["admin_providers.field.name_hint.edit"]()
            : m["admin_providers.field.name_hint.new"]()
        }
      />

      {llmForm ? (
        <Select
          label={m["admin_providers.field.provider"]()}
          value={selection}
          onChange={(event) => chooseProvider(event.target.value)}
          hint={providerHint}
        >
          {fromFiles.length > 0 && (
            <optgroup label={m["admin_providers.group.from_files"]()}>
              {fromFiles.map((entry) => (
                // i18n: server text — the catalogue entry's own name.
                <option key={entry.id} value={`c:${entry.id}`}>
                  {entry.name}
                </option>
              ))}
            </optgroup>
          )}
          {/* Servers the administrator runs come next and are named for what
              matters at import: they have no price list, so their models come
              in free. Under one flat list they sat among the vendors, and the
              generic type that every hosted-service form defaults to asked for
              a price on every model. */}
          {ownServer.length > 0 && (
            <optgroup label={m["admin_providers.group.own_server"]()}>
              {ownServer.map((entry) => (
                // i18n: server text — the catalogue entry's own name.
                <option key={entry.id} value={`c:${entry.id}`}>
                  {entry.name}
                </option>
              ))}
            </optgroup>
          )}
          <optgroup label={m["admin_providers.group.hosted"]()}>
            {hosted.map((entry) => (
              // i18n: server text — the catalogue entry's own name.
              <option key={entry.id} value={`c:${entry.id}`}>
                {entry.name}
              </option>
            ))}
            <option value="g:openai">
              {m["admin_providers.type.generic_openai"]()}
            </option>
            {hasAnthropic && (
              <option value="g:anthropic">
                {m["admin_providers.type.generic_anthropic"]()}
              </option>
            )}
          </optgroup>
          {selection === "legacy" && (
            <option value="legacy" disabled>
              {m["admin_providers.type.legacy"]({
                plugin: pluginLabel(plugins.data, plugin),
              })}
            </option>
          )}
        </Select>
      ) : (
        <Select
          label={m["admin_providers.field.type"]()}
          value={plugin}
          onChange={(event) => {
            followTypeEndpoint(event.target.value);
            setPlugin(event.target.value);
          }}
          hint={
            // i18n: server text — the plugin's own description.
            chosen ? chosen.description : m["admin_providers.field.type_hint"]()
          }
        >
          {(plugins.data ?? []).map((entry) => (
            <option key={entry.name} value={entry.is_default ? "" : entry.name}>
              {entry.label}
              {entry.kind === "router"
                ? m["admin_providers.field.type_router_suffix"]()
                : ""}
            </option>
          ))}
        </Select>
      )}

      {/* Only offered where the type can support more than one, and only a type
          that asserts its reported figure is the real charge can. */}
      {modes.length > 1 && (
        <Select
          label={m["admin_providers.field.billing"]()}
          value={effectiveMode}
          onChange={(event) => {
            setBillingChosen(true);
            setBillingMode(
              event.target.value as "own_prices" | "provider_reported",
            );
          }}
          hint={m["admin_providers.field.billing_hint"]()}
        >
          <option value="own_prices">
            {m["admin_providers.field.billing_own_prices"]()}
          </option>
          <option value="provider_reported">
            {m["admin_providers.field.billing_provider_reported"]()}
          </option>
        </Select>
      )}

      {/* Admission happens before the request and the provider's figure arrives
          after it, which is why prices are still needed in this mode. */}
      {effectiveMode === "provider_reported" && (
        <Notice tone="warn">
          {chosen?.default_billing_mode === "provider_reported"
            ? m["admin_providers.field.billing_reported_upstream"]()
            : m["admin_providers.field.billing_warning"]()}
        </Notice>
      )}

      <Input
        label={m["admin_providers.field.base_url"]()}
        value={baseUrl}
        onChange={(event) => setBaseUrl(event.target.value)}
        placeholder={
          selectedEntry?.base_url_example ??
          m["admin_providers.field.base_url_placeholder"]()
        }
        hint={m["admin_providers.field.base_url_hint"]()}
      />

      {/* Per-vendor notes from the catalogue entry: for a self-hosted server,
          the flags it needs started with for tools and reasoning. */}
      {selectedEntry && selectedEntry.notes.length > 0 && (
        <Notice
          tone="info"
          title={m["admin_providers.field.notes_title"]({
            name: selectedEntry.name,
          })}
        >
          <ul className="list-disc pl-5">
            {selectedEntry.notes.map((note) => (
              // i18n: server text — the catalogue entry's own notes.
              <li key={note}>{note}</li>
            ))}
          </ul>
        </Notice>
      )}

      <Input
        label={m["admin_providers.field.api_key"]()}
        type="password"
        value={apiKey}
        onChange={(event) => setApiKey(event.target.value)}
        autoComplete="new-password"
        placeholder={
          editing && provider?.has_api_key
            ? m["admin_providers.field.api_key_placeholder_unchanged"]()
            : m["admin_providers.field.api_key_placeholder_none"]()
        }
        hint={
          editing && provider?.has_api_key
            ? m["admin_providers.field.api_key_hint_edit"]({
                // i18n: server text — the API's own hint for the stored key.
                hint: provider.api_key_hint,
              })
            : m["admin_providers.field.api_key_hint_new"]()
        }
      />

      {editing && provider?.has_api_key && (
        <Checkbox
          checked={clearKey}
          disabled={apiKey.length > 0}
          onChange={(event) => setClearKey(event.target.checked)}
          label={m["admin_providers.field.remove_key"]()}
        />
      )}

      <Input
        label={m["admin_providers.field.prefix"]()}
        value={prefix}
        onChange={(event) => setPrefix(event.target.value)}
        placeholder={m["admin_providers.field.prefix_placeholder"]()}
        hint={
          <>
            {/* The prefix is joined with no separator and the owner asked for
                that to stay true (P42): the preview is what makes "none" safe,
                since "whisper" + "faster-whisper-small" reads as one word. */}
            <span data-testid="prefix-preview" aria-live="polite">
              {m["admin_providers.field.prefix_preview"]({
                sample: PREFIX_SAMPLE,
                name: `${prefix}${PREFIX_SAMPLE}`,
              })}
            </span>
            <br />
            {m["admin_providers.field.prefix_hint"]()}{" "}
            {m["admin_providers.field.prefix_rename"]()}
          </>
        }
      />

      <Input
        label={m["admin_providers.field.description"]()}
        value={description}
        onChange={(event) => setDescription(event.target.value)}
        placeholder={m["admin_providers.field.description_placeholder"]()}
      />
      </div>
    </Dialog>
  );
}
