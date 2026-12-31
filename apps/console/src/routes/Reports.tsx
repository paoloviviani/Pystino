/**
 * A person's own consumption, in detail.
 *
 * The split from Quotas is deliberate and is the point of this page existing:
 * Quotas answers "where am I against my limits", which is a glance. This
 * answers "what did I actually spend it on", which is a sitting-down question —
 * and it is where the report's caveats belong.
 *
 * Those caveats used to sit on the console's first page beside the spend figure, where they
 * were the loudest thing on a screen most people open to check one number.
 * They are not decoration: "9 requests are charged from our price table"
 * changes what the total means. But they are for the person reading the
 * breakdown, not the person checking their balance.
 */

import { Button, Card, Money, Notice, Select, Spinner, Stat, SummaryStrip, Table } from "@llmp/ui";
import type { Column } from "@llmp/ui";
import { useState } from "react";

import { PageHeader } from "../components/PageHeader";
import { Disclosures } from "../components/Disclosures";
import { UsagePlots } from "../components/UsagePlots";
import { downloadCsv } from "../lib/api";
import { recentPeriods } from "../lib/periods";
import { useMe, useMyReport } from "../lib/queries";
import type { UsageReportRow } from "../lib/types";
import {
  FILTERS,
  MUTED,
  PAGE,
  STATS,
} from "../lib/layout";
import { formatNumber } from "../lib/format";
import { m } from "../paraglide/messages.js";

/**
 * No "by user": every row would be the reader, and a breakdown whose every
 * answer is your own name is a control that looks broken. No "by day" or
 * "total" either: the chart is the by-day view and the tiles are the total.
 *
 * One control drives the chart and the table, so the two cannot disagree.
 */
const BREAKDOWNS = [
  { value: "model", label: m["reports.breakdown.model"] },
  { value: "provider", label: m["reports.breakdown.provider"] },
  { value: "group", label: m["reports.breakdown.group"] },
  { value: "api_key", label: m["reports.breakdown.api_key"] },
] as const;

type Breakdown = (typeof BREAKDOWNS)[number]["value"];

export function Reports() {
  const periods = recentPeriods();
  const [period, setPeriod] = useState(periods[0]?.value ?? "");
  const [groupBy, setGroupBy] = useState<Breakdown>("model");

  const report = useMyReport(period, groupBy);
  // Usage on the user's own providers (bring your own key) is a separate
  // figure, never added to the above: it is not what their quotas and groups
  // are charged. Asked for only by a user who can have any.
  const me = useMe();
  const canOwnKeys = me.data?.capabilities?.byok === true;
  const ownKeys = useMyReport(period, "model", "", true, canOwnKeys);
  const currency = report.data?.currency ?? "EUR";
  // Image, audio and search columns appear only when the period has such
  // usage: a column of dashes is noise on most accounts.
  const rows = report.data?.rows ?? [];
  const uses = {
    images: rows.some((row) => row.images > 0),
    audio: rows.some((row) => Number(row.audio_seconds) > 0),
    searches: rows.some((row) => row.searches > 0),
    own_searches: rows.some((row) => row.own_searches > 0),
  };
  const totalCost = Number(report.data?.totals.cost ?? 0);

  const allColumns: Column<UsageReportRow>[] = [
    { key: "label", header: headingFor(groupBy), render: (row) => row.label },
    {
      key: "requests",
      header: m["reports.column.requests"](),
      numeric: true,
      render: (row) => formatNumber(row.requests),
    },
    {
      key: "tokens",
      header: m["reports.column.tokens"](),
      numeric: true,
      render: (row) => formatNumber(row.total_tokens),
    },
    {
      key: "images",
      header: m["reports.column.images"](),
      numeric: true,
      // A dash, not a zero: most rows are not image rows, and a column of
      // zeroes reads as "none were generated" rather than "not applicable".
      render: (row) =>
        row.images ? formatNumber(row.images) : <span className={MUTED}>—</span>,
    },
    {
      key: "audio",
      header: m["reports.column.audio"](),
      numeric: true,
      // A dash, not a zero, for the reason the images column has one. Seconds
      // as billed (a minute rate is applied to them), so the figure reconciles
      // with the provider's invoice.
      hideBelow: "md",
      render: (row) =>
        Number(row.audio_seconds) > 0 ? (
          formatNumber(Number(row.audio_seconds))
        ) : (
          <span className={MUTED}>—</span>
        ),
    },
    {
      key: "searches",
      header: m["reports.column.searches"](),
      numeric: true,
      // Same dash rule as images, and the column exists for a sharper reason:
      // this charge lands on ordinary chat rows, so without it part of the
      // spend has no visible cause at all (ADR 0058).
      hideBelow: "md",
      render: (row) =>
        row.searches ? formatNumber(row.searches) : <span className={MUTED}>—</span>,
    },
    {
      key: "own_searches",
      header: m["reports.column.own_searches"](),
      numeric: true,
      // Beside that column rather than folded into it, and the header says
      // "own" for the same reason: one is the provider searching while it
      // serves a request, the other is this deployment calling a search API.
      // Added together they reconcile against neither invoice.
      //
      // These are billed per request at the price set for their backend, and
      // that is in Cost. The ones no price covered sit in Cost as zero, so the
      // cell names them: a count with a silent gap in the money beside it would
      // read as free. The disclosures say the rest in words.
      hideBelow: "md",
      render: (row) =>
        row.own_searches ? (
          <>
            {formatNumber(row.own_searches)}
            {row.unpriced_own_searches > 0 && (
              <span className={MUTED}>
                {" "}
                {m["reports.own_searches_unpriced"]({ count: row.unpriced_own_searches })}
              </span>
            )}
          </>
        ) : (
          <span className={MUTED}>—</span>
        ),
    },
    {
      key: "share",
      header: m["reports.column.share"](),
      numeric: true,
      hideBelow: "md",
      render: (row) => {
        // Of the spend in the period. A dash when nothing was spent, rather
        // than a share of zero.
        if (!(totalCost > 0)) return <span className={MUTED}>—</span>;
        const percent = Math.round((Number(row.cost) / totalCost) * 100);
        return <span>{percent < 1 ? "<1%" : `${percent}%`}</span>;
      },
    },
    {
      key: "cost",
      header: m["reports.column.cost"](),
      numeric: true,
      // A model row with a native figure reports it in the price's currency
      // (ADR 0054) — that is what the counterparty charges — while the total
      // and every aggregate stay in the billing currency.
      render: (row) =>
        row.native_cost !== null && row.native_currency ? (
          <Money amount={row.native_cost} currency={row.native_currency} />
        ) : (
          <Money amount={row.cost} currency={currency} />
        ),
    },
  ];

  const columns = allColumns.filter(
    (column) => !(column.key in uses) || uses[column.key as keyof typeof uses],
  );

  return (
    <div className={PAGE}>
      <PageHeader title={m["reports.title"]()} subtitle={m["reports.subtitle"]()} />

      <Card>
        <div className={FILTERS}>
          <Select
            label={m["reports.filter.period"]()}
            value={period}
            onChange={(event) => setPeriod(event.target.value)}
          >
            {/* i18n: server text — the period labels are built by lib/periods.ts,
                which is outside the conversion. */}
            {periods.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </Select>
          <Select
            label={m["reports.filter.group_by"]()}
            value={groupBy}
            onChange={(event) => setGroupBy(event.target.value as Breakdown)}
          >
            {BREAKDOWNS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label()}
              </option>
            ))}
          </Select>
        </div>
      </Card>

      <Card>
        {report.isPending && <Spinner label={m["reports.running"]()} />}
        {report.error ? (
          <Notice tone="danger" title={m["reports.error.title"]()}>
            {/* i18n: server text — the API's own error message. */}
            {report.error instanceof Error ? report.error.message : m["reports.error.unknown"]()}
          </Notice>
        ) : null}
        {report.data && (
          <>
            <div className={STATS}>
              <Stat
                label={m["reports.stat.spend"]({ period: report.data.period.label })}
                value={<Money amount={report.data.totals.cost} currency={currency} />}
                detail={report.data.period.days_cut ?? m["reports.stat.period_detail"]({ timezone: report.data.period.timezone })}
              />
              <Stat
                label={m["reports.stat.requests"]()}
                value={formatNumber(report.data.totals.requests)}
                detail={m["reports.stat.tokens_detail"]({ tokens: report.data.totals.total_tokens })}
              />
              <Stat
                label={m["reports.stat.measured"]()}
                value={m["reports.stat.measured_value"]({ percent: measuredPercent(report.data.totals) })}
                detail={
                  measuredPercent(report.data.totals) < 100
                    ? m["reports.stat.measured_detail.incomplete"]()
                    : m["reports.stat.measured_detail.complete"]()
                }
                tone={measuredPercent(report.data.totals) < 100 ? "warn" : "ok"}
              />
            </div>
          </>
        )}
      </Card>

      {/* Pinned to the caller server-side (/api/me), like the table, and
          following the breakdown control above so the two cannot disagree. */}
      <UsagePlots
        splits={["model", "provider", "group", "api_key"]}
        followSplit={groupBy}
        useChartReport={(splitBy) => useMyReport(period, "day", splitBy)}
      />

      <Card title={m["reports.breakdown_card"]()} flush>
        {report.isPending ? (
          <Spinner />
        ) : (
          <>
            {report.data && (
              <div className="px-5 pb-3">
                <SummaryStrip
                  headline={m["reports.row_count"]({ count: report.data.rows.length })}
                  detail={m["reports.summary_detail"]({
                    period: report.data.period.label,
                    breakdown: headingLowerFor(groupBy),
                  })}
                  active={report.data.rows.length > 0}
                  actions={
                    <Button
                      onClick={() =>
                        downloadCsv(
                          `/api/me/reports/usage.csv?period=${encodeURIComponent(
                            period,
                          )}&group_by=${encodeURIComponent(groupBy)}`,
                        )
                      }
                    >
                      {m["reports.export_csv"]()}
                    </Button>
                  }
                />
              </div>
            )}
            <Table
              columns={columns}
              rows={report.data?.rows ?? []}
              rowKey={(row, index) => row.key ?? `row-${index}`}
              footer={report.data?.totals}
              empty={m["reports.empty"]()}
              caption={m["reports.caption"]({
                period: report.data?.period.label ?? m["reports.caption_period_fallback"](),
                breakdown: headingLowerFor(groupBy),
              })}
            />
            {report.data && (
              <div className="p-5">
                {/* The caveats collapse to one line; the component keeps the
                    API's wording verbatim and remembers the choice per page. */}
                <Disclosures
                  notes={report.data.disclosures}
                  storageKey="llmp.console.disclosures.reports"
                />
              </div>
            )}
          </>
        )}
      </Card>

      {canOwnKeys && (
        <Card
          title={m["reports.own_keys.title"]()}
          description={m["reports.own_keys.description"]()}
          flush
        >
          {ownKeys.isPending ? (
            <Spinner />
          ) : ownKeys.error ? (
            <div className="p-5">
              <Notice tone="danger" title={m["reports.error.title"]()}>
                {/* i18n: server text — the API's own error message. */}
                {ownKeys.error instanceof Error ? ownKeys.error.message : m["reports.error.unknown"]()}
              </Notice>
            </div>
          ) : (
            <>
              <div className="p-5">
                <div className={STATS}>
                  <Stat
                    label={m["reports.own_keys.requests"]()}
                    value={formatNumber(ownKeys.data?.totals.requests ?? 0)}
                    detail={m["reports.stat.tokens_detail"]({
                      tokens: ownKeys.data?.totals.total_tokens ?? 0,
                    })}
                  />
                  <Stat
                    label={m["reports.own_keys.cost"]()}
                    value={
                      <Money
                        amount={ownKeys.data?.totals.cost ?? "0"}
                        currency={ownKeys.data?.currency ?? currency}
                      />
                    }
                    detail={m["reports.own_keys.cost_detail"]()}
                  />
                </div>
              </div>
              <Table
                columns={[
                  { ...columns[0]!, header: headingFor("model") },
                  columns[1]!,
                  columns[2]!,
                  columns[columns.length - 1]!,
                ]}
                rows={ownKeys.data?.rows ?? []}
                rowKey={(row, index) => row.key ?? `own-${index}`}
                empty={m["reports.own_keys.empty"]()}
                caption={m["reports.own_keys.title"]()}
              />
            </>
          )}
        </Card>
      )}
    </div>
  );
}

function headingFor(groupBy: string): string {
  return (
    {
      model: m["reports.heading.model"](),
      provider: m["reports.heading.provider"](),
      group: m["reports.heading.group"](),
      api_key: m["reports.heading.api_key"](),
    }[groupBy] ?? m["reports.heading.other"]()
  );
}

/** The same nouns in the case the sentences need; see AdminReports.tsx. */
function headingLowerFor(groupBy: string): string {
  return (
    {
      model: m["reports.heading_lower.model"](),
      provider: m["reports.heading_lower.provider"](),
      group: m["reports.heading_lower.group"](),
      api_key: m["reports.heading_lower.api_key"](),
    }[groupBy] ?? m["reports.heading_lower.other"]()
  );
}

/** How much of the spend rests on usage the provider actually reported. */
function measuredPercent(totals: UsageReportRow): number {
  const unmeasured = totals.estimated_requests + totals.unavailable_requests;
  if (totals.requests === 0) return 100;
  return Math.round(((totals.requests - unmeasured) / totals.requests) * 100);
}
