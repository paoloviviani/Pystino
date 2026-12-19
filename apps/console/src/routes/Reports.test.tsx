/**
 * A person's own usage, and the caveats that qualify it.
 *
 * The split this file exists to pin: the numbers are on Overview, the
 * *explanation* of the numbers is here. Both are the same API response; which
 * screen shows which half is the decision.
 */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { jsonResponse } from "../test-helpers";
import type { UsageReport } from "../lib/types";
import { Reports } from "./Reports";

function report(overrides: Partial<UsageReport> = {}): UsageReport {
  return {
    period: {
      kind: "month",
      label: "2026-08",
      start: "2026-08-01",
      end: "2026-09-01",
      timezone: "Europe/Rome",
      days_cut: "Days are cut at 00:00 Europe/Rome (UTC+01:00 at the start of this period).",
    },
    currency: "EUR",
    group_by: "model",
    split_by: null,
    rows: [
      {
        key: "m1",
        label: "gpt-4o",
        split_key: null,
        split_label: null,
        requests: 12,
        prompt_tokens: 900,
        completion_tokens: 300,
        total_tokens: 1200,
        images: 0,
        searches: 0,
        own_searches: 0,
        unpriced_own_searches: 0,
        audio_seconds: "0",
        cost: "0.003",
        native_cost: null,
        native_currency: null,
        estimated_requests: 0,
        unavailable_requests: 0,
        estimated_disconnected_requests: 0,
        via_alias_requests: 0,
      },
    ],
    totals: {
      key: null,
      label: "Total",
      split_key: null,
      split_label: null,
      requests: 12,
      prompt_tokens: 900,
      completion_tokens: 300,
      total_tokens: 1200,
      images: 0,
      searches: 0,
      own_searches: 0,
      unpriced_own_searches: 0,
      audio_seconds: "0",
      cost: "3.250000000000",
      native_cost: null,
      native_currency: null,
      estimated_requests: 0,
      unavailable_requests: 0,
      estimated_disconnected_requests: 0,
      via_alias_requests: 0,
    },
    disclosures: [],
    reconciliation: [],
    ...overrides,
  };
}

function respondWith(body: UsageReport) {
  return vi.fn(async (_input: RequestInfo | URL) => jsonResponse(body));
}

function renderScreen() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Reports />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  vi.unstubAllGlobals();
});

beforeEach(() => {
  // The disclosures remember their open-or-closed choice per page; one
  // test's expanded section must not leak into the next test's render.
  window.localStorage.clear();
});

describe("Reports", () => {
  it("collapses the caveats to one line, and shows them verbatim on expand", async () => {
    // Wording a caveat twice — once in the API, once here — is how the two end
    // up disagreeing about what the number means.
    const note = "9 request(s) are charged from our price table: their provider reported none.";
    const second = "Searches through the gateway's own backends are counted and never priced.";
    vi.stubGlobal("fetch", respondWith(report({ disclosures: [note, second] })));
    renderScreen();

    const toggle = await screen.findByRole("button", { name: /2 notes about these figures/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    // One line, not two paragraphs: the accessibility tree sees the summary
    // alone until it opens.
    expect(screen.getAllByRole("note")).toHaveLength(1);
    const user = userEvent.setup();
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const notes = screen.getAllByRole("note");
    expect(notes.map((el) => el.textContent)).toContain(note);
    expect(notes.map((el) => el.textContent)).toContain(second);
  });

  it("names the searches no price covered beside the count, and shows their cost", async () => {
    // A search billed from its backend's price is in Spend; one nobody priced
    // sits there as zero, so the cell says how many. Silence would read as free.
    const base = report();
    const row = base.rows[0]!;
    vi.stubGlobal(
      "fetch",
      respondWith(
        report({
          rows: [{ ...row, own_searches: 5, unpriced_own_searches: 2, cost: "0.035" }],
        }),
      ),
    );
    renderScreen();

    expect(await screen.findByText("(2 unpriced)")).toBeInTheDocument();
    expect(screen.getByText("€0.035")).toBeInTheDocument();
  });

  it("shows the seconds of audio on a transcription row, a dash elsewhere", async () => {
    const base = report();
    const row = base.rows[0]!;
    vi.stubGlobal(
      "fetch",
      respondWith(
        report({
          rows: [
            { ...row, audio_seconds: "754.5", cost: "0.0754" },
            { ...row, key: "other", label: "gpt-4o-mini", audio_seconds: "0" },
          ],
        }),
      ),
    );
    renderScreen();

    expect(await screen.findByText("754.5")).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Audio (s)" })).toBeInTheDocument();
  });

  it("does not mention unpriced searches when every search had a price", async () => {
    const base = report();
    const row = base.rows[0]!;
    vi.stubGlobal(
      "fetch",
      respondWith(report({ rows: [{ ...row, own_searches: 5, unpriced_own_searches: 0 }] })),
    );
    renderScreen();

    await screen.findByText("gpt-4o");
    expect(screen.queryByText(/unpriced/)).toBeNull();
  });

  it("remembers this page's open-or-closed choice", async () => {
    vi.stubGlobal(
      "fetch",
      respondWith(report({ disclosures: ["A first note.", "A second note."] })),
    );
    const first = renderScreen();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: /2 notes/ }));
    expect(window.localStorage.getItem("llmp.console.disclosures.reports")).toBe("true");
    first.unmount();

    renderScreen();
    expect(await screen.findByRole("button", { name: /2 notes/ })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
  });

  it("shows the person's own spend and breakdown", async () => {
    vi.stubGlobal("fetch", respondWith(report()));
    renderScreen();

    await waitFor(() => expect(screen.getAllByText("€3.25").length).toBeGreaterThan(0));
    expect(screen.getByText("gpt-4o")).toBeInTheDocument();
  });

  it("states where days are cut", async () => {
    vi.stubGlobal("fetch", respondWith(report()));
    renderScreen();

    expect(await screen.findByText(/Days are cut at 00:00 Europe\/Rome/)).toBeInTheDocument();
  });

  it("reads its own usage, never everyone's", async () => {
    // The one thing that must not drift: this screen is /api/me, and pointing
    // it at the admin report would show a person the whole deployment.
    const fetchMock = respondWith(report());
    vi.stubGlobal("fetch", fetchMock);
    renderScreen();

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const urls = fetchMock.mock.calls.map((call) => String(call[0]));
    // "/api/me" itself is the identity the page reads its capabilities from.
    expect(urls.every((url) => url.startsWith("/api/me"))).toBe(true);
  });

  it("shows the user's own keys apart, never added to the figures above", async () => {
    const own = report({
      rows: [{ ...report().rows[0]!, label: "my/llama", requests: 4, cost: "0.5" }],
      totals: { ...report().totals, requests: 4, cost: "0.5" },
    });
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/me") return jsonResponse({ capabilities: { byok: true } });
      return jsonResponse(url.includes("own_keys=true") ? own : report());
    });
    vi.stubGlobal("fetch", fetchMock);
    renderScreen();

    expect(await screen.findByText("Your own keys")).toBeInTheDocument();
    expect(await screen.findByText("my/llama")).toBeInTheDocument();
    const urls = fetchMock.mock.calls.map((call) => String(call[0]));
    expect(urls.some((url) => url.includes("own_keys=true"))).toBe(true);
    // The main report is asked for without the flag: its meaning is unchanged.
    expect(urls.some((url) => url.startsWith("/api/me/reports/usage") && !url.includes("own_keys"))).toBe(true);
  });

  it("has no own-keys section, and never asks for one, without the capability", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) =>
      String(input) === "/api/me"
        ? jsonResponse({ capabilities: { byok: false } })
        : jsonResponse(report()),
    );
    vi.stubGlobal("fetch", fetchMock);
    renderScreen();

    await waitFor(() => expect(screen.getByText("gpt-4o")).toBeInTheDocument());
    expect(screen.queryByText("Your own keys")).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.some((call) => String(call[0]).includes("own_keys"))).toBe(false);
  });

  it("offers no breakdown by user, day or total", async () => {
    // Every row would be the reader for "user". "Day" is the chart and
    // "total" is the tiles.
    vi.stubGlobal("fetch", respondWith(report()));
    renderScreen();

    const breakdown = await screen.findByLabelText("Group by");
    const options = Array.from(breakdown.querySelectorAll("option")).map((o) => o.value);
    expect(options).toEqual(["model", "provider", "group", "api_key"]);
  });

  it("says plainly when there is no usage", async () => {
    const empty = report({
      rows: [],
      totals: { ...report().totals, requests: 0, total_tokens: 0, cost: "0" },
    });
    vi.stubGlobal("fetch", respondWith(empty));
    renderScreen();

    // A totals row of zeroes rather than an empty state: the table shows its
    // footer whenever there is one, which is the admin report's behaviour too.
    // "You spent nothing" said as €0.00 in a total is clearer than a table that
    // vanishes.
    await waitFor(() => expect(screen.getAllByText("€0.00").length).toBeGreaterThan(0));
    expect(screen.getByText("Total")).toBeInTheDocument();
  });

  it("drives the table and the chart from one control", async () => {
    const user = userEvent.setup({ delay: null });
    const fetchMock = respondWith(report());
    vi.stubGlobal("fetch", fetchMock);
    renderScreen();

    await screen.findByLabelText("Group by");
    expect(screen.queryByLabelText("Chart breakdown")).not.toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("Group by"), "provider");
    const urls = () => fetchMock.mock.calls.map((call) => String(call[0]));
    await waitFor(() => {
      expect(urls().some((url) => url.includes("group_by=provider"))).toBe(true);
      expect(urls().some((url) => url.includes("group_by=day") && url.includes("split_by=provider"))).toBe(true);
    });
  });

  it("charts only its own usage, with no split by user", async () => {
    const fetchMock = respondWith(report());
    vi.stubGlobal("fetch", fetchMock);
    renderScreen();

    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some((call) => String(call[0]).includes("split_by=model")),
      ).toBe(true),
    );
    const urls = fetchMock.mock.calls.map((call) => String(call[0]));
    // "/api/me" itself is the identity the page reads its capabilities from.
    expect(urls.every((url) => url.startsWith("/api/me"))).toBe(true);
    expect(urls.some((url) => url.includes("split_by=user"))).toBe(false);
  });

  it("shows each row's share of the spend, and only the columns the period uses", async () => {
    vi.stubGlobal("fetch", respondWith(report()));
    renderScreen();

    await screen.findByText("gpt-4o");
    expect(screen.getByRole("columnheader", { name: "Share" })).toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "Images" })).not.toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "Searches" })).not.toBeInTheDocument();
  });

  it("shows the image column once the period has images", async () => {
    const base = report();
    vi.stubGlobal(
      "fetch",
      respondWith(report({ rows: [{ ...base.rows[0]!, images: 4 }] })),
    );
    renderScreen();

    expect(await screen.findByRole("columnheader", { name: "Images" })).toBeInTheDocument();
  });
});
