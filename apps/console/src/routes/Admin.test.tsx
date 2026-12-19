import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { jsonResponse } from "../test-helpers";
import { Admin } from "./Admin";

/**
 * The administration landing page: what needs a look.
 *
 * It is not a menu (the sidebar is). What is pinned here is that each fact
 * raises exactly the item it should, that a source which failed to answer is
 * never read as "all clear", and that the page says so while it is still asking.
 */

interface World {
  redaction?: unknown;
  identity?: unknown;
  providers?: unknown[];
  models?: unknown;
  limits?: unknown[];
  health?: unknown;
  counts?: unknown;
  /** URLs that answer 403 (a rejection is not retried). */
  broken?: string[];
}

const HEALTHY: Required<Omit<World, "broken">> = {
  redaction: { enabled: true, engine: "regex" },
  identity: [{ id: "idp1" }],
  providers: [{ id: "p1", name: "acme", is_active: true, unpriced_model_count: 0, out_of_credit_at: null }],
  models: { items: [], total: 0, limit: 1, offset: 0, counts: { chat: { total: 3, needs_price: 0 } } },
  limits: [],
  health: { windows: [] },
  counts: { awaiting_approval: 0, invited: 0, active: 1, disabled: 0 },
};

function stub(world: World = {}) {
  const w = { ...HEALTHY, ...world };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (world.broken?.some((part) => url.includes(part))) {
        return new Response(JSON.stringify({ error: { message: "down" } }), { status: 403 });
      }
      if (url.includes("/api/admin/redaction")) return jsonResponse(w.redaction);
      // A plain array on the wire, not a page: sent as the gateway sends it.
      if (url.includes("/api/admin/identity-providers")) return new Response(JSON.stringify(w.identity));
      if (url.includes("/api/admin/providers")) return jsonResponse(w.providers);
      if (url.includes("/api/admin/models")) return jsonResponse(w.models);
      if (url.includes("/api/admin/limits")) return jsonResponse(w.limits);
      if (url.includes("/api/admin/quota/health")) return jsonResponse(w.health);
      if (url.includes("/status-counts")) return jsonResponse(w.counts);
      return jsonResponse([]);
    }),
  );
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Admin />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => vi.unstubAllGlobals());

const rule = (overrides: Record<string, unknown>) => ({
  id: "r1",
  name: "daily",
  scope: "group",
  metric: "cost",
  applies_to: "aggregate",
  limit_value: "10",
  current_value: "1",
  is_active: true,
  ...overrides,
});

describe("Admin", () => {
  it("says so when nothing needs a look", async () => {
    stub();
    renderPage();
    expect(await screen.findByText("Nothing needs a look")).toBeInTheDocument();
  });

  it("raises each problem with a link to the screen that fixes it", async () => {
    stub({
      redaction: { enabled: false, engine: "noop" },
      identity: [],
      providers: [
        { id: "p1", name: "a", is_active: false, unpriced_model_count: 0, out_of_credit_at: null },
        { id: "p2", name: "b", is_active: true, unpriced_model_count: 0, out_of_credit_at: "2026-12-18T10:00:00Z" },
      ],
      models: { ...(HEALTHY.models as object), counts: { chat: { total: 3, needs_price: 2 }, ocr: { total: 1, needs_price: 1 } } },
      limits: [rule({ id: "r1", current_value: "10" }), rule({ id: "r2", current_value: "9" })],
      health: { windows: [{ rule_id: "r1", is_active: true, difference: "0.5" }] },
      counts: { awaiting_approval: 1, invited: 0, active: 1, disabled: 0 },
    });
    renderPage();

    const list = await screen.findByRole("list", { name: "Things that need a look" });
    // Sources answer one by one; the list is complete when the last has.
    await waitFor(() => expect(within(list).getAllByRole("listitem")).toHaveLength(9));
    const items = within(list).getAllByRole("listitem");
    expect(items.map((item) => item.getAttribute("data-item"))).toEqual([
      "privacy_off",
      "no_sign_in",
      "quota_exhausted",
      "providers_out_of_credit",
      "providers_off",
      "models_unpriced",
      "quota_near",
      "quota_drift",
      "users_awaiting",
    ]);
    expect(within(list).getByText("3 models have no price")).toBeInTheDocument();
    expect(within(list).getByText("1 quota is at its limit")).toBeInTheDocument();
    expect(within(list).getByText("1 user is waiting for approval")).toBeInTheDocument();
    const hrefs = within(list)
      .getAllByRole("link")
      .map((link) => link.getAttribute("href"));
    expect(hrefs).toEqual([
      "/admin/privacy",
      "/admin/settings",
      "/admin/quotas",
      "/admin/providers",
      "/admin/providers",
      "/admin/models",
      "/admin/quotas",
      "/admin/quotas/health",
      "/admin/users",
    ]);
  });

  it("does not call a source it could not read all clear", async () => {
    stub({ broken: ["/api/admin/limits"] });
    renderPage();
    expect(await screen.findByText("Some checks could not run")).toBeInTheDocument();
    expect(screen.queryByText("Nothing needs a look")).not.toBeInTheDocument();
  });

  it("ignores an inactive rule's counter", async () => {
    stub({ health: { windows: [{ rule_id: "r1", is_active: false, difference: "5" }] } });
    renderPage();
    await waitFor(() => expect(screen.getByText("Nothing needs a look")).toBeInTheDocument());
  });
});
