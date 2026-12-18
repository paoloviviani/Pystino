import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement } from "react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiKey, Me, UsageReport } from "../lib/types";
import { jsonResponse } from "../test-helpers";
import { Overview } from "./Overview";

/**
 * What this screen must get right is not layout, it is honesty about money:
 * amounts come from the API as strings and are never recomputed here, and the
 * API's caveats are shown rather than quietly dropped.
 */

const ME: Me = {
  id: "u1",
  email: "alice@example.org",
  display_name: "Alice",
  is_admin: false,
  groups: [{ id: "g1", name: "research", description: null }],
  default_billing_group: { id: "g1", name: "research", description: null },
  issuer: "local",
  has_password: true,
  capabilities: { code_agents: true, api_keys: true, local_connectors: true, byok: false, console: true },
  chat_enabled: true,
  chat_url: "",
};

function report(overrides: Partial<UsageReport> = {}): UsageReport {
  return {
    period: {
      label: "2026-08",
      kind: "month",
      start: "2026-07-31T22:00:00Z",
      end: "2026-08-31T22:00:00Z",
      timezone: "Europe/Rome",
      days_cut: null,
    },
    group_by: "model",
    split_by: null,
    currency: "EUR",
    rows: [
      {
        key: "gpt-ish",
        label: "gpt-ish",
        split_key: null,
        split_label: null,
        requests: 12,
        prompt_tokens: 1000,
        completion_tokens: 500,
        total_tokens: 1500,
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
    ],
    totals: {
      key: null,
      label: "total",
      split_key: null,
      split_label: null,
      requests: 12,
      prompt_tokens: 1000,
      completion_tokens: 500,
      total_tokens: 1500,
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


function respondWith(body: UsageReport, keys: unknown[] = []) {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    const payload = url.includes("/reports/usage") ? body : keys;
    return jsonResponse(payload);
  });
}

function apiKey(overrides: Partial<ApiKey> = {}): ApiKey {
  return {
    id: "k1",
    name: "laptop",
    prefix: "sk-live-abcd",
    billing_group: { id: "g1", name: "research", description: null },
    created_at: "2026-08-01T10:00:00Z",
    expires_at: null,
    revoked_at: null,
    last_used_at: null,
    ...overrides,
  };
}

interface Calls {
  minted: unknown[];
  revoked: string[];
  deleted: string[];
}

/**
 * A directory of keys that can be minted from, revoked and deleted, so the
 * tests assert on what the server was actually asked for rather than only on
 * what rendered.
 *
 * The secret is supplied by the fake for the same reason the real API supplies
 * it exactly once: the client must never be able to derive or re-request it.
 */
function keyRoutes(existing: ApiKey[], calls: Calls = { minted: [], revoked: [], deleted: [] }) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";

    if (url.includes("/reports/usage")) return jsonResponse(report());

    if (url.includes("/api/me/keys")) {
      if (method === "POST") {
        const body = JSON.parse(String(init?.body));
        calls.minted.push(body);
        return jsonResponse(
          { ...apiKey({ id: "new", name: body.name }), secret: "sk-live-THE-ONLY-COPY" },
          201,
        );
      }
      if (method === "DELETE" && url.endsWith("/permanent")) {
        // .../keys/{id}/permanent — the id is one segment up.
        calls.deleted.push(url.split("/").at(-2) ?? "");
        return new Response(null, { status: 204 });
      }
      if (method === "DELETE") {
        calls.revoked.push(url.split("/").pop() ?? "");
        return jsonResponse(apiKey({ revoked_at: "2026-08-16T10:00:00Z" }));
      }
      return jsonResponse({ items: existing, total: existing.length, limit: 200, offset: 0 });
    }
    return jsonResponse([]);
  });
}

function renderScreen(element: ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{element}</MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  // Pinned so the period picker's default is deterministic; without it the
  // suite would exercise a different month every month.
  vi.setSystemTime(new Date(2026, 7, 15));
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("Overview", () => {
  it("shows the total the API reported, formatted but not recomputed", async () => {
    vi.stubGlobal("fetch", respondWith(report()));
    renderScreen(<Overview me={ME} />);

    // At most three decimals: this screen is for a person reading what they
    // spent, and the ledger's twelve places are noise here. "At most", so a
    // round amount is written the way money is written — €3.25, not €3.250.
    await waitFor(() => expect(screen.getAllByText("€3.25").length).toBeGreaterThan(0));
  });

  it("rounds spend to milli, rather than showing the ledger's full precision", async () => {
    const tiny = report({
      rows: [{ ...report().rows[0]!, cost: "0.001497172000" }],
      totals: { ...report().totals, cost: "0.001497172000" },
    });
    vi.stubGlobal("fetch", respondWith(tiny));
    renderScreen(<Overview me={ME} />);

    await waitFor(() => expect(screen.getAllByText("€0.001").length).toBeGreaterThan(0));
    expect(screen.queryByText("€0.001497172")).not.toBeInTheDocument();
  });

  it("says 'less than' rather than telling someone they spent nothing", async () => {
    // Capping the decimals must not reintroduce the misleading zero that full
    // precision existed to avoid.
    const sliver = report({
      rows: [{ ...report().rows[0]!, cost: "0.000000400000" }],
      totals: { ...report().totals, cost: "0.000000400000" },
    });
    vi.stubGlobal("fetch", respondWith(sliver));
    renderScreen(<Overview me={ME} />);

    await waitFor(() => expect(screen.getAllByText("< €0.001").length).toBeGreaterThan(0));
  });

  it("names the period and its timezone", async () => {
    vi.stubGlobal("fetch", respondWith(report()));
    renderScreen(<Overview me={ME} />);

    await waitFor(() => expect(screen.getByText(/Spend · 2026-08/)).toBeInTheDocument());
    expect(screen.getByText(/Europe\/Rome/)).toBeInTheDocument();
  });

  it("does not put the report's caveats on the balance screen", async () => {
    // They belong on Your usage, where somebody is reading the breakdown they
    // qualify. Beside a single spend figure they were the loudest thing on a
    // screen most people open to check one number.
    const note = "3 of 12 requests have estimated token counts: the provider did not report usage.";
    vi.stubGlobal("fetch", respondWith(report({ disclosures: [note] })));
    renderScreen(<Overview me={ME} />);

    await waitFor(() => expect(screen.getAllByText(/Spend/).length).toBeGreaterThan(0));
    expect(screen.queryByText(note)).not.toBeInTheDocument();
  });

  it("asks for the current month by default", async () => {
    const fetchMock = respondWith(report());
    vi.stubGlobal("fetch", fetchMock);
    renderScreen(<Overview me={ME} />);

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const urls = fetchMock.mock.calls.map((call) => String(call[0]));
    expect(urls.some((url) => url.includes("period=2026-08"))).toBe(true);
  });

  it("says so plainly when there is no usage", async () => {
    const empty = report({
      rows: [],
      totals: { ...report().totals, requests: 0, total_tokens: 0, cost: "0" },
    });
    vi.stubGlobal("fetch", respondWith(empty));
    renderScreen(<Overview me={ME} />);

    await waitFor(() => expect(screen.getAllByText("€0.00").length).toBeGreaterThan(0));
  });

  describe("API keys", () => {
    const setup = () => userEvent.setup({ delay: null, advanceTimers: vi.advanceTimersByTime });

    async function openMintDialog(user: ReturnType<typeof userEvent.setup>) {
      await waitFor(() => expect(screen.getByText("API keys")).toBeInTheDocument());
      await user.click(screen.getByRole("button", { name: "New key" }));
      return within(await screen.findByRole("dialog"));
    }

    it("mints a key and shows the secret", async () => {
      const user = setup();
      const calls: Calls = { minted: [], revoked: [], deleted: [] };
      vi.stubGlobal("fetch", keyRoutes([], calls));
      renderScreen(<Overview me={ME} />);

      const dialog = await openMintDialog(user);
      await user.type(dialog.getByLabelText("Name"), "notebook");
      await user.click(dialog.getByRole("button", { name: "Create" }));

      await waitFor(() =>
        expect(screen.getByText("sk-live-THE-ONLY-COPY")).toBeInTheDocument(),
      );
      expect(calls.minted).toEqual([
        { name: "notebook", billing_group_id: null, expires_in_days: null },
      ]);
    });

    it("says the secret will not be shown again, and does not show it again", async () => {
      // The whole promise of the screen. The gateway keeps a hash, so a secret
      // that reappears anywhere would mean the console had kept a copy of the
      // one thing it must not keep.
      const user = setup();
      vi.stubGlobal("fetch", keyRoutes([]));
      renderScreen(<Overview me={ME} />);

      const dialog = await openMintDialog(user);
      await user.click(dialog.getByRole("button", { name: "Create" }));
      await waitFor(() =>
        expect(screen.getByText("sk-live-THE-ONLY-COPY")).toBeInTheDocument(),
      );
      expect(screen.getByText(/cannot be shown again/i)).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: "Done" }));
      const reopened = await openMintDialog(user);

      expect(screen.queryByText("sk-live-THE-ONLY-COPY")).not.toBeInTheDocument();
      // Back to the form, not a blank panel where the secret used to be.
      expect(reopened.getByRole("button", { name: "Create" })).toBeInTheDocument();
    });

    it("sends the chosen billing group and expiry", async () => {
      const user = setup();
      const calls: Calls = { minted: [], revoked: [], deleted: [] };
      vi.stubGlobal("fetch", keyRoutes([], calls));
      renderScreen(<Overview me={ME} />);

      const dialog = await openMintDialog(user);
      await user.selectOptions(dialog.getByLabelText("Billing group"), "g1");
      await user.selectOptions(dialog.getByLabelText("Expires"), "90");
      await user.click(dialog.getByRole("button", { name: "Create" }));

      await waitFor(() => expect(calls.minted.length).toBe(1));
      expect(calls.minted[0]).toEqual({
        name: "",
        billing_group_id: "g1",
        expires_in_days: 90,
      });
    });

    it("offers 1-day and 7-day expiry", async () => {
      const user = setup();
      const calls: Calls = { minted: [], revoked: [], deleted: [] };
      vi.stubGlobal("fetch", keyRoutes([], calls));
      renderScreen(<Overview me={ME} />);

      const dialog = await openMintDialog(user);
      await user.selectOptions(dialog.getByLabelText("Billing group"), "g1");
      await user.selectOptions(dialog.getByLabelText("Expires"), "1");
      expect(dialog.getByRole("option", { name: "In 7 days" })).toBeTruthy();
      await user.click(dialog.getByRole("button", { name: "Create" }));
      await waitFor(() => expect(calls.minted[0]).toMatchObject({ expires_in_days: 1 }));
    });

    it("warns before the click when no group can be resolved", async () => {
      // The API refuses this with a good sentence, but a key that cannot be
      // billed is worth catching before it is asked for.
      const user = setup();
      vi.stubGlobal("fetch", keyRoutes([]));
      renderScreen(<Overview me={{ ...ME, default_billing_group: null }} />);

      // Scoped: the Groups stat tile says "No default billing group" too, and
      // the point here is that the *dialog* says it, where it can be acted on.
      const dialog = await openMintDialog(user);
      expect(dialog.getByText(/no default billing group/i)).toBeInTheDocument();
    });

    it("shows the API's refusal rather than a generic one", async () => {
      const user = setup();
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          if (String(input).includes("/reports/usage")) return jsonResponse(report());
          if ((init?.method ?? "GET") === "POST") {
            return new Response(
              JSON.stringify({ error: { message: "Set a default billing group first." } }),
              { status: 400, headers: { "content-type": "application/json" } },
            );
          }
          return jsonResponse({ items: [], total: 0, limit: 200, offset: 0 });
        }),
      );
      renderScreen(<Overview me={ME} />);

      const dialog = await openMintDialog(user);
      await user.click(dialog.getByRole("button", { name: "Create" }));

      await waitFor(() =>
        expect(screen.getByText("Set a default billing group first.")).toBeInTheDocument(),
      );
    });

    it("explains the refusal instead of offering Create to a person without the capability", async () => {
      // ADR 0096: the key page reads /api/me's `api_keys` answer. No button,
      // so there is no 403 to catch — the refusal is stated where Create
      // would have been.
      vi.stubGlobal("fetch", keyRoutes([]));
      renderScreen(<Overview me={{ ...ME, capabilities: { code_agents: true, api_keys: false, local_connectors: true, byok: false, console: true } }} />);

      await waitFor(() =>
        expect(screen.getByText(/may not use API keys/i)).toBeInTheDocument(),
      );
      expect(screen.queryByRole("button", { name: "New key" })).not.toBeInTheDocument();
    });

    it("asks before revoking, and says the bill is unaffected", async () => {
      const user = setup();
      const calls: Calls = { minted: [], revoked: [], deleted: [] };
      vi.stubGlobal("fetch", keyRoutes([apiKey()], calls));
      renderScreen(<Overview me={ME} />);

      await waitFor(() => expect(screen.getByText("laptop")).toBeInTheDocument());
      await user.click(screen.getByRole("button", { name: "Revoke" }));

      const dialog = within(await screen.findByRole("dialog"));
      expect(screen.getByText(/usage history is unaffected/i)).toBeInTheDocument();
      // Nothing sent on opening the confirmation.
      expect(calls.revoked).toEqual([]);

      await user.click(dialog.getByRole("button", { name: "Revoke key" }));
      await waitFor(() => expect(calls.revoked).toEqual(["k1"]));
    });

    it("offers nothing to revoke on a key that is already revoked", async () => {
      vi.stubGlobal("fetch", keyRoutes([apiKey({ revoked_at: "2026-08-10T10:00:00Z" })]));
      renderScreen(<Overview me={ME} />);

      await waitFor(() => expect(screen.getByText("Revoked")).toBeInTheDocument());
      expect(screen.queryByRole("button", { name: "Revoke" })).not.toBeInTheDocument();
    });

    it("asks before deleting, and says what is actually lost", async () => {
      const user = setup();
      const calls: Calls = { minted: [], revoked: [], deleted: [] };
      vi.stubGlobal("fetch", keyRoutes([apiKey()], calls));
      renderScreen(<Overview me={ME} />);

      await waitFor(() => expect(screen.getByText("laptop")).toBeInTheDocument());
      await user.click(screen.getByRole("button", { name: "Delete" }));

      const dialog = within(await screen.findByRole("dialog"));
      // The trade named before the click: spend survives, the label does not.
      expect(screen.getByText(/attributed to you and your billing group/i)).toBeInTheDocument();
      expect(calls.deleted).toEqual([]);

      await user.click(dialog.getByRole("button", { name: "Delete permanently" }));
      await waitFor(() => expect(calls.deleted).toEqual(["k1"]));
    });

    it("offers delete even on a key that is already revoked", async () => {
      // A revoked entry is exactly the clutter delete exists to prune.
      vi.stubGlobal("fetch", keyRoutes([apiKey({ revoked_at: "2026-08-10T10:00:00Z" })]));
      renderScreen(<Overview me={ME} />);

      await waitFor(() => expect(screen.getByText("Revoked")).toBeInTheDocument());
      expect(screen.getByRole("button", { name: "Delete" })).toBeInTheDocument();
    });
  });

  describe("Configure opencode", () => {
    const setup = () => userEvent.setup({ delay: null, advanceTimers: vi.advanceTimersByTime });
    const ONE_LINER = `curl -fsSL ${window.location.origin}/opencode/install.sh | bash`;

    it("offers the one-liner for this console's own origin, and a way to read how it works", async () => {
      vi.stubGlobal("fetch", keyRoutes([]));
      renderScreen(<Overview me={ME} />);

      await waitFor(() => expect(screen.getByText("API keys")).toBeInTheDocument());
      expect(screen.getByText("Configure opencode with Pystino")).toBeInTheDocument();
      const command = screen.getByLabelText("Command to configure opencode");
      expect(command).toHaveTextContent(window.location.origin);
      expect(command).toHaveTextContent("/opencode/install.sh");
      expect(command.textContent).toBe(ONE_LINER);

      const link = screen.getByRole("link", { name: "How it works" });
      expect(link).toHaveAttribute(
        "href",
        "https://paoloviviani.github.io/Pystino/coding-agents/#point-opencode-at-the-gateway-with-a-script",
      );
    });

    it("shows it again, as the next step, once a key has been minted", async () => {
      const user = setup();
      vi.stubGlobal("fetch", keyRoutes([]));
      renderScreen(<Overview me={ME} />);

      await waitFor(() => expect(screen.getByText("API keys")).toBeInTheDocument());
      await user.click(screen.getByRole("button", { name: "New key" }));
      const dialog = within(await screen.findByRole("dialog"));
      expect(dialog.queryByText("Next: configure opencode")).not.toBeInTheDocument();
      await user.click(dialog.getByRole("button", { name: "Create" }));

      await waitFor(() => expect(dialog.getByText("Next: configure opencode")).toBeInTheDocument());
      expect(dialog.getByLabelText("Command to configure opencode").textContent).toBe(ONE_LINER);
      // The command is not the secret: the key must still appear exactly once.
      expect(screen.getAllByText("sk-live-THE-ONLY-COPY")).toHaveLength(1);
    });
  });

  it("shows the error the API gave rather than a generic one", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify({ error: { message: "'nope' is not a period." } }), {
          status: 400,
          headers: { "content-type": "application/json" },
        }),
      ),
    );
    renderScreen(<Overview me={ME} />);

    await waitFor(() =>
      expect(screen.getAllByText("'nope' is not a period.").length).toBeGreaterThan(0),
    );
  });
});
