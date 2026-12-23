import { Badge, Money, Select, Tooltip } from "@llmp/ui";
import type { ReactNode } from "react";
import { useState } from "react";
import { Link } from "react-router";
import {
  groupByProvider,
  ratesFor,
  statusOf,
  unitOf,
} from "../lib/modelCatalogue";
import type {
  CatalogueRow,
  Filters,
  KindTab,
  ModelStatus,
  PriceUnit,
} from "../lib/modelCatalogue";
import type { AdminModel, AdminProvider } from "../lib/types";
import { formatDateTime } from "../lib/format";
import { CODE, MUTED } from "../lib/layout";
import { m } from "../paraglide/messages.js";
import { ApiName } from "./ApiName";
import {
  BracesIcon,
  ChevronIcon,
  EyeIcon,
  LightbulbIcon,
  MicIcon,
  TagIcon,
  WrenchIcon,
} from "./icons";

/**
 * The Models screen's body: a tab per kind, one table per tab, rows grouped by
 * provider (the owner's mockup of 2026-12-03, backlog P45).
 *
 * The selected kind lives in the URL (`?kind=`), so a reload or a pasted link
 * lands on the same tab. Provider, status and "Local only" are client-side over
 * the page the API returned: `/api/admin/models` filters by `q` and
 * `provider_id` only, and neither a status nor "self-hosted" is a column it can
 * query. The tab counts are over that same page, before those filters, so a
 * tab does not change its number when a filter is typed.
 */

/** Class names joined, falsy ones dropped. */
function cx(...parts: (string | false | null | undefined)[]): string {
  return parts.filter(Boolean).join(" ");
}

const KNOWN_TITLES: Record<string, () => string> = {
  chat: m["admin_models.section.chat"],
  embedding: m["admin_models.section.embedding"],
  rerank: m["admin_models.section.rerank"],
  ocr: m["admin_models.section.ocr"],
  transcription: m["admin_models.section.transcription"],
  speech: m["admin_models.section.speech"],
  decision: m["admin_models.section.decision"],
  image: m["admin_models.section.image"],
};

const titleOf = (kind: string) => KNOWN_TITLES[kind]?.() ?? kind;

const KNOWN_ENDPOINTS: Record<string, () => string> = {
  chat: m["admin_models.endpoint.chat"],
  embedding: m["admin_models.endpoint.embedding"],
  rerank: m["admin_models.endpoint.rerank"],
  ocr: m["admin_models.endpoint.ocr"],
  transcription: m["admin_models.endpoint.transcription"],
  speech: m["admin_models.endpoint.speech"],
  decision: m["admin_models.endpoint.decision"],
  image: m["admin_models.endpoint.image"],
};

const endpointOf = (kind: string) => KNOWN_ENDPOINTS[kind]?.() ?? "";

const STATUS_LABEL: Record<ModelStatus, () => string> = {
  active: m["admin_models.status.active"],
  needs_price: m["admin_models.status.needs_price"],
  provider_off: m["admin_models.status.provider_off"],
  inactive: m["admin_models.status.inactive"],
};

const STATUS_REASON: Record<ModelStatus, () => string> = {
  active: m["admin_models.status.active_reason"],
  needs_price: m["admin_models.status.needs_price_reason"],
  provider_off: m["admin_models.status.provider_off_reason"],
  inactive: m["admin_models.status.inactive_reason"],
};

const STATUS_TONE = {
  active: "ok",
  needs_price: "warn",
  provider_off: "danger",
  inactive: "neutral",
} as const;

const STATUSES: ModelStatus[] = ["active", "needs_price", "provider_off", "inactive"];

/** Provider, status and "Local only", for the row beside the search box. */
export function ModelFilters({
  providers,
  filters,
  onChange,
}: {
  providers: AdminProvider[];
  filters: Filters;
  onChange: (next: Filters) => void;
}) {
  // Search backends and the deployment's own plumbing are not on this screen.
  const sorted = providers
    .filter((provider) => provider.kind !== "search" && provider.kind !== "internal")
    .map((provider) => [provider.id, provider.name] as const)
    .sort((a, b) => a[1].localeCompare(b[1]));
  return (
    <>
      <div className="min-w-44">
        <Select
          label={m["admin_models.filter.provider"]()}
          value={filters.provider}
          onChange={(event) => onChange({ ...filters, provider: event.target.value })}
        >
          <option value="">{m["admin_models.filter.provider_all"]()}</option>
          {sorted.map(([key, name]) => (
            <option key={key} value={key}>
              {name}
            </option>
          ))}
        </Select>
      </div>
      <div className="min-w-44">
        <Select
          label={m["admin_models.filter.status"]()}
          value={filters.status}
          onChange={(event) =>
            onChange({ ...filters, status: event.target.value as ModelStatus | "" })
          }
        >
          <option value="">{m["admin_models.filter.status_any"]()}</option>
          {STATUSES.map((status) => (
            <option key={status} value={status}>
              {STATUS_LABEL[status]()}
            </option>
          ))}
        </Select>
      </div>
      <label className="flex cursor-pointer items-center gap-2 pb-2 text-body">
        <input
          type="checkbox"
          checked={filters.localOnly}
          onChange={(event) => onChange({ ...filters, localOnly: event.target.checked })}
        />
        {m["admin_models.filter.local_only"]()}
      </label>
    </>
  );
}

/** One tab: a kind, how many models it holds, how many of those need a price. */
export interface KindTabInfo {
  kind: KindTab;
  count: number;
  needPrice: number;
}

export function ModelCatalogue({
  tabs,
  selected,
  onSelect,
  rows,
  providers,
  emptyFiltered,
  mine = false,
  renderActions,
  caption,
}: {
  /** From the server's `counts`, over everything the search and filters match. */
  tabs: KindTabInfo[];
  selected: KindTab;
  onSelect: (kind: KindTab) => void;
  /** The selected kind's rows for the current page, already filtered by the server. */
  rows: CatalogueRow[];
  providers: AdminProvider[];
  /** Whether a filter or search is narrowing the list, for the empty sentence. */
  emptyFiltered: boolean;
  /** A user's own private models: no access column, and the request name is copyable. */
  mine?: boolean;
  renderActions: (row: CatalogueRow) => ReactNode;
  caption: (section: string) => string;
}) {
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(new Set());
  const choose = onSelect;

  const move = (from: number, step: number) => {
    const target = tabs[(from + step + tabs.length) % tabs.length]!;
    choose(target.kind);
    document.getElementById(`models-tab-${target.kind}`)?.focus();
  };

  const groups = groupByProvider(rows, providers);
  const unit = unitOf(selected);
  const title = titleOf(selected);

  const toggle = (key: string) =>
    setCollapsed((current) => {
      const next = new Set(current);
      if (!next.delete(key)) next.add(key);
      return next;
    });

  return (
    <div>
      <div
        role="tablist"
        aria-label={m["admin_models.tabs_label"]()}
        className="flex gap-1 overflow-x-auto border-b border-line px-3"
      >
        {tabs.map((tab, index) => {
          const on = tab.kind === selected;
          return (
            <button
              key={tab.kind}
              type="button"
              role="tab"
              id={`models-tab-${tab.kind}`}
              aria-selected={on}
              aria-controls="models-panel"
              tabIndex={on ? 0 : -1}
              onClick={() => choose(tab.kind)}
              onKeyDown={(event) => {
                if (event.key === "ArrowRight") {
                  event.preventDefault();
                  move(index, 1);
                } else if (event.key === "ArrowLeft") {
                  event.preventDefault();
                  move(index, -1);
                }
              }}
              className={cx(
                "-mb-px flex cursor-pointer items-center gap-2 border-b-2 bg-transparent px-3 py-2.5 text-body whitespace-nowrap",
                on
                  ? "border-accent font-semibold text-ink"
                  : "border-transparent text-ink-muted hover:text-ink",
              )}
            >
              {titleOf(tab.kind)}
              <span
                className={cx(
                  "rounded-full px-2 text-small tabular-nums",
                  on ? "bg-accent-subtle text-accent" : "bg-sunken text-ink-muted",
                )}
              >
                {tab.count}
              </span>
              {tab.needPrice > 0 && (
                <span
                  className="rounded-full bg-warn-subtle px-2 text-small tabular-nums text-warn"
                  title={m["admin_models.tab.need_price"]({ count: tab.needPrice })}
                  aria-label={m["admin_models.tab.need_price"]({ count: tab.needPrice })}
                  role="img"
                >
                  {tab.needPrice}
                </span>
              )}
            </button>
          );
        })}
      </div>

      <div
        role="tabpanel"
        id="models-panel"
        aria-labelledby={`models-tab-${selected}`}
      >
        <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 px-5 pt-5 pb-3">
          <h2 className="text-heading font-semibold leading-tight">{title}</h2>
          {endpointOf(selected) && (
            <span className={`${CODE} ${MUTED} text-small`}>{endpointOf(selected)}</span>
          )}
        </div>

        {rows.length === 0 ? (
          <p className={`${MUTED} px-5 pb-6 text-center`}>
            {emptyFiltered ? m["admin_models.empty_filtered"]() : m["admin_models.empty"]()}
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-dense max-sm:block [&_td_button]:px-2.5 [&_td_button]:py-1 [&_td_button]:text-dense">
              <caption className="sr-only">{caption(title)}</caption>
              <thead className="max-sm:sr-only">
                <tr>
                  <Th>{m["admin_models.column.model"]()}</Th>
                  <Th hide="md">{m["admin_models.column.capabilities"]()}</Th>
                  <PriceHeads unit={unit} />
                  {!mine && <Th hide="lg">{m["admin_models.column.access"]()}</Th>}
                  <Th>{m["admin_models.column.status"]()}</Th>
                  <Th>
                    <span className="sr-only">{m["admin_models.column.actions"]()}</span>
                  </Th>
                </tr>
              </thead>
              {groups.map((group) => {
                const key = `${selected}:${group.key}`;
                const closed = collapsed.has(key);
                const name = group.name || m["admin_models.group.aliases"]();
                return (
                  <tbody key={group.key} className="max-sm:block">
                    <tr className="max-sm:block">
                      <td colSpan={9} className="border-y border-line-quiet bg-sunken p-0 max-sm:block">
                        <button
                          type="button"
                          aria-expanded={!closed}
                          onClick={() => toggle(key)}
                          className="flex w-full cursor-pointer items-center gap-2 bg-transparent py-1.5 pr-5 pl-5 text-left text-dense text-ink"
                        >
                          <ChevronIcon
                            className={cx("size-4 shrink-0 transition-transform", closed && "-rotate-90")}
                          />
                          <span className="font-semibold">{name}</span>
                          {group.selfHosted && <Tag tone="ok">{m["admin_models.tag.local"]()}</Tag>}
                          {group.eu && <Tag tone="accent">{m["admin_models.tag.eu"]()}</Tag>}
                          {group.router && <Tag>{m["admin_models.tag.router"]()}</Tag>}
                          <span className={MUTED}>
                            <span aria-hidden="true">· </span>
                            {m["admin_models.group.count"]({ count: group.rows.length })}
                          </span>
                        </button>
                      </td>
                    </tr>
                    {!closed &&
                      group.rows.map((row) => (
                        <ModelRow
                          key={row.key}
                          row={row}
                          unit={unit}
                          mine={mine}
                          actions={renderActions(row)}
                        />
                      ))}
                  </tbody>
                );
              })}
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

/*
 * Under `sm` a row is not a table row but a small block: the name and the
 * actions menu on the first line, the status and the price on the second, what
 * it can do and who may use it on the third. Same cells, same order in the
 * document (so a screen reader and the tests read one row, not two); flex with
 * `order`, and the row's own ::before/::after as the two line breaks.
 */
const CELL =
  "border-b border-line-quiet px-3 py-2 align-baseline first:pl-5 last:pr-5 " +
  "max-sm:border-0 max-sm:p-0! max-sm:text-left";
const HIDE = {
  // Hidden between sm and the breakpoint only: a phone's stacked row has room.
  md: "sm:max-md:hidden",
  lg: "sm:max-lg:hidden",
} as const;
const ROW =
  "max-sm:flex max-sm:flex-wrap max-sm:items-center max-sm:gap-x-3 max-sm:gap-y-1.5 " +
  "max-sm:border-b max-sm:border-line-quiet max-sm:px-4 max-sm:py-3 " +
  "max-sm:before:order-3 max-sm:before:basis-full max-sm:before:content-[''] " +
  "max-sm:after:order-6 max-sm:after:basis-full max-sm:after:content-['']";

function Th({
  children,
  hide,
  numeric,
}: {
  children: ReactNode;
  hide?: keyof typeof HIDE;
  numeric?: boolean;
}) {
  return (
    <th
      scope="col"
      className={cx(
        "border-b border-line bg-sunken px-3 py-1.5 text-left text-dense font-semibold whitespace-nowrap text-ink first:pl-5 last:pr-5",
        numeric && "text-right",
        hide && HIDE[hide],
      )}
    >
      {children}
    </th>
  );
}

function PriceHeads({ unit }: { unit: PriceUnit }) {
  switch (unit) {
    case "chat":
      return (
        <>
          <Th numeric>{m["admin_models.column.price_in"]()}</Th>
          <Th numeric>{m["admin_models.column.price_out"]()}</Th>
        </>
      );
    case "mtok":
      return <Th numeric>{m["admin_models.column.price_mtok"]()}</Th>;
    case "minute":
      return <Th numeric>{m["admin_models.column.price_minute"]()}</Th>;
    case "speech":
      return <Th numeric>{m["admin_models.column.price_speech"]()}</Th>;
    case "page":
      return <Th numeric>{m["admin_models.column.price_page"]()}</Th>;
    case "image":
      return <Th numeric>{m["admin_models.column.price_image"]()}</Th>;
  }
}

function Tag({ children, tone = "neutral" }: { children: ReactNode; tone?: "ok" | "accent" | "neutral" }) {
  return (
    <span
      className={cx(
        "rounded-full px-2 text-small font-medium",
        tone === "ok" && "bg-ok-subtle text-ok",
        tone === "accent" && "bg-accent-subtle text-accent",
        tone === "neutral" && "border border-line text-ink-muted",
      )}
    >
      {children}
    </span>
  );
}

function ModelRow({
  row,
  unit,
  mine,
  actions,
}: {
  row: CatalogueRow;
  unit: PriceUnit;
  mine: boolean;
  actions: ReactNode;
}) {
  const status = statusOf(row);
  return (
    <tr className={ROW}>
      <td className={cx(CELL, "max-sm:order-1 max-sm:min-w-0 max-sm:flex-1 max-sm:break-words")}>
        <div>
          <Link to={row.href}>{row.displayName || row.name}</Link>
        </div>
        {mine ? (
          <div>
            <ApiName name={row.name} />
          </div>
        ) : (
          row.displayName && <div className={`${CODE} ${MUTED}`}>{row.name}</div>
        )}
        {row.alias ? (
          <div className="text-small text-accent">
            {m["admin_models.alias_line"]({
              target: row.alias.target,
              provider: row.alias.provider ?? "—",
            })}
            {row.alias.more > 0 && (
              <span className={MUTED}> {m["admin_models.alias_more"]({ count: row.alias.more })}</span>
            )}
          </div>
        ) : (
          row.model && (
            <div
              className={`${CODE} ${MUTED} block max-w-36 truncate text-small sm:max-w-[min(26rem,70vw)]`}
              title={row.model.upstream_model}
            >
              {row.model.upstream_model}
            </div>
          )
        )}
      </td>
      <td className={cx(CELL, HIDE.md, "max-sm:order-7")}>
        {row.model ? <CapabilityIcons model={row.model} /> : <span className={MUTED}>—</span>}
      </td>
      <PriceCells row={row} unit={unit} />
      {!mine && (
        <td className={cx(CELL, HIDE.lg, "whitespace-nowrap text-ink-muted max-sm:order-8")}>
          <Access row={row} />
        </td>
      )}
      <td className={cx(CELL, "whitespace-nowrap max-sm:order-4")}>
        <StatusPill status={status} />
        {!row.alias && row.model?.provider_out_of_credit_at && (
          <span
            title={m["provider_credit.since"]({
              time: formatDateTime(row.model.provider_out_of_credit_at),
            })}
          >
            {" "}
            <Badge tone="danger">{m["provider_credit.badge"]()}</Badge>
          </span>
        )}
      </td>
      <td className={cx(CELL, "max-sm:order-2 max-sm:shrink-0")}>{actions}</td>
    </tr>
  );
}

function StatusPill({ status }: { status: ModelStatus }) {
  return (
    <span title={STATUS_REASON[status]()}>
      <Badge
        tone={STATUS_TONE[status]}
        icon={<span aria-hidden="true" className="ml-0.5 size-1.5 rounded-full bg-current" />}
      >
        {STATUS_LABEL[status]()}
      </Badge>
    </span>
  );
}

function Access({ row }: { row: CatalogueRow }) {
  if (row.isPublic) return <>{m["admin_models.access.public"]()}</>;
  const parts = [
    row.groups > 0 ? m["admin_models.access.groups"]({ count: row.groups }) : null,
    row.users > 0 ? m["admin_models.access.users"]({ count: row.users }) : null,
  ].filter(Boolean);
  if (parts.length === 0) {
    return (
      <>
        <span aria-hidden="true">—</span>
        <span className="sr-only">{m["admin_models.access.nobody"]()}</span>
      </>
    );
  }
  return <>{parts.join(" · ")}</>;
}

function PriceCells({ row, unit }: { row: CatalogueRow; unit: PriceUnit }) {
  const rates = ratesFor(row.kind, row.price, row.selfHosted);
  const tokens = unit === "chat" || rates.perToken;
  const span = tokens ? 2 : 1;
  // A phone has no column headers, so each figure carries its own unit.
  const base = cx(
    CELL,
    "text-right tabular-nums whitespace-nowrap max-sm:order-5",
    "max-sm:before:mr-1 max-sm:before:text-small max-sm:before:text-ink-muted max-sm:before:content-[attr(data-label)]",
  );
  const unitLabel = {
    chat: m["admin_models.column.price_in"](),
    mtok: m["admin_models.column.price_mtok"](),
    minute: m["admin_models.column.price_minute"](),
    page: m["admin_models.column.price_page"](),
    image: m["admin_models.column.price_image"](),
    speech: m["admin_models.column.price_speech"](),
  }[unit];
  if (rates.primary === null) {
    return (
      <td className={base} colSpan={span}>
        <Badge tone="warn">{m["admin_models.badge.no_price"]()}</Badge>
      </td>
    );
  }
  const currency = row.price?.currency ?? "EUR";
  const zero = (value: string | null) => value === null || Number(value) === 0;
  if (row.selfHosted && zero(rates.primary) && zero(rates.secondary)) {
    return (
      <td className={cx(base, "text-ok")} colSpan={span}>
        {m["admin_models.price.free_self_hosted"]()}
      </td>
    );
  }
  const digits = unit === "minute" || unit === "page" || unit === "image" ? 4 : undefined;
  const money = (value: string) => <Money amount={value} currency={currency} maxDecimals={digits} />;
  if (tokens) {
    return (
      <>
        <td className={base} data-label={m["admin_models.column.price_in"]()}>
          {money(rates.primary)}
        </td>
        <td className={base} data-label={m["admin_models.column.price_out"]()}>
          {rates.secondary !== null ? money(rates.secondary) : "—"}
        </td>
      </>
    );
  }
  if (unit === "speech") {
    // Each row names its own unit: the column mixes the two.
    return (
      <td className={base} data-label={unitLabel}>
        {money(rates.primary)}{" "}
        {rates.perCharacter ? (
          <>
            {m["admin_models.price.per_mchar"]()}
            {rates.secondary !== null && (
              <>
                {" + "}
                {money(rates.secondary)} {m["admin_models.price.per_mtok"]()}
              </>
            )}
          </>
        ) : (
          m["admin_models.price.per_mtok"]()
        )}
      </td>
    );
  }
  return (
    <td className={base} data-label={unitLabel}>
      {money(rates.primary)}
    </td>
  );
}

const CAP_ICON: Record<string, typeof EyeIcon> = {
  image: EyeIcon,
  audio: MicIcon,
  tools: WrenchIcon,
  reasoning: LightbulbIcon,
  json_mode: BracesIcon,
};

const CAP_LABEL: Record<string, () => string> = {
  image: m["admin_models.cap.image"],
  audio: m["admin_models.cap.audio"],
  tools: m["admin_models.cap.tools"],
  reasoning: m["admin_models.cap.reasoning"],
  json_mode: m["admin_models.cap.json_mode"],
};

/**
 * What a model accepts and can do, as icons with the words in a tooltip and an
 * aria-label. Text is not shown (every model takes text); an empty set reads
 * "not stated", never "cannot" (ADR 0031).
 */
export function CapabilityIcons({ model }: { model: AdminModel }) {
  const shown = [
    ...model.input_modalities.filter((item) => item !== "text"),
    ...model.supported_features,
  ];
  if (shown.length === 0) {
    return (
      <span className={MUTED}>
        <span aria-hidden="true">—</span>
        <span className="sr-only">{m["capabilities.not_stated"]()}</span>
      </span>
    );
  }
  return (
    <div className="flex gap-1.5">
      {shown.map((item) => {
        const Icon = CAP_ICON[item] ?? TagIcon;
        const label = CAP_LABEL[item]?.() ?? item.replace(/_/g, " ");
        return (
          <Tooltip key={item} label={label}>
            <span
              role="img"
              aria-label={label}
              tabIndex={0}
              className="grid size-6 cursor-default place-items-center rounded-md bg-sunken text-ink-muted"
            >
              <Icon className="size-3.5" />
            </span>
          </Tooltip>
        );
      })}
    </div>
  );
}
