import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AddQuotaDialog, KeyLimitsDialog, OwnQuotaActions } from "../components/SelfQuotas";
import type { ApiKey } from "../lib/types";
import { jsonResponse } from "../test-helpers";

const KEY: ApiKey = {
  id: "k1",
  name: "ci",
  prefix: "sk-live-abcd",
  billing_group: null,
  created_at: "2026-08-01T10:00:00Z",
  expires_at: null,
  revoked_at: null,
  last_used_at: null,
  can_be_shown: false,
};

function rule(overrides: Record<string, unknown> = {}) {
  return {
    id: "r1",
    name: "mine",
    scope: "api_key",
    scope_id: "k1",
    metric: "requests",
    window_seconds: 3600,
    period: null,
    window_label: "1 hour",
    limit_value: "100",
    applies_to: "aggregate",
    overrides_each_user: false,
    self_imposed: true,
    provider_id: null,
    provider_name: null,
    model_id: null,
    model_name: null,
    is_active: true,
    current_value: null,
    reserved: null,
    last_reset_at: null,
    ...overrides,
  };
}

const PROVIDERS = [
  { id: "p1", name: "OpenAI", byok: false },
  { id: "p2", name: "My Custom Provider", byok: true },
];

interface Seen {
  method: string;
  url: string;
  body: unknown;
}

function stub(rules: unknown[], seen: Seen[]) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      const url = String(input);
      seen.push({ method, url, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      if (method === "DELETE") return new Response(null, { status: 204 });
      if (method === "POST") return jsonResponse(rule(), 201);
      if (url.endsWith("/api/me/limits/providers")) return jsonResponse({ items: PROVIDERS });
      return jsonResponse({ items: rules, total: rules.length, limit: 200, offset: 0 });
    }),
  );
}

function renderIt(element: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(<QueryClientProvider client={client}>{element}</QueryClientProvider>);
}

afterEach(() => vi.unstubAllGlobals());

describe("self-imposed quotas", () => {
  it("adds a quota on the user with the chosen window and limit", async () => {
    const seen: Seen[] = [];
    stub([], seen);
    const user = userEvent.setup();
    renderIt(<AddQuotaDialog open onClose={() => {}} />);

    await user.selectOptions(screen.getByLabelText("What to limit"), "requests");
    await user.selectOptions(screen.getByLabelText("Period"), "w:86400");
    await user.type(screen.getByLabelText("Limit"), "200");
    await user.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(seen.some((s) => s.method === "POST")).toBe(true));
    expect(seen.find((s) => s.method === "POST")?.body).toEqual({
      name: "",
      api_key_id: null,
      model_name: null,
      provider_id: null,
      metric: "requests",
      window_seconds: 86400,
      period: null,
      limit_value: "200",
    });
  });

  it("sends a calendar period and a model name", async () => {
    const seen: Seen[] = [];
    stub([], seen);
    const user = userEvent.setup();
    renderIt(<AddQuotaDialog open onClose={() => {}} />);

    await user.type(screen.getByLabelText("Limit"), "5");
    await user.type(screen.getByLabelText("Only this model (optional)"), "claude-opus");
    await user.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(seen.some((s) => s.method === "POST")).toBe(true));
    expect(seen.find((s) => s.method === "POST")?.body).toMatchObject({
      metric: "cost",
      period: "month",
      window_seconds: null,
      model_name: "claude-opus",
    });
  });

  it("sends the chosen provider", async () => {
    const seen: Seen[] = [];
    stub([], seen);
    const user = userEvent.setup();
    renderIt(<AddQuotaDialog open onClose={() => {}} />);

    await screen.findByRole("option", { name: "OpenAI" });
    await user.selectOptions(screen.getByLabelText("Only this provider (optional)"), "p1");
    await user.type(screen.getByLabelText("Limit"), "5");
    await user.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(seen.some((s) => s.method === "POST")).toBe(true));
    expect(seen.find((s) => s.method === "POST")?.body).toMatchObject({
      provider_id: "p1",
      model_name: null,
    });
  });

  it("labels and sends a user's own (BYOK) provider", async () => {
    const seen: Seen[] = [];
    stub([], seen);
    const user = userEvent.setup();
    renderIt(<AddQuotaDialog open onClose={() => {}} />);

    await screen.findByRole("option", { name: "My Custom Provider (yours)" });
    await user.selectOptions(screen.getByLabelText("Only this provider (optional)"), "p2");
    await user.type(screen.getByLabelText("Limit"), "5");
    await user.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(seen.some((s) => s.method === "POST")).toBe(true));
    expect(seen.find((s) => s.method === "POST")?.body).toMatchObject({
      provider_id: "p2",
      model_name: null,
    });
  });

  it("drops the provider and model for a search count", async () => {
    const seen: Seen[] = [];
    stub([], seen);
    const user = userEvent.setup();
    renderIt(<AddQuotaDialog open onClose={() => {}} />);

    await screen.findByRole("option", { name: "OpenAI" });
    await user.selectOptions(screen.getByLabelText("Only this provider (optional)"), "p1");
    await user.type(screen.getByLabelText("Only this model (optional)"), "claude-opus");
    await user.selectOptions(screen.getByLabelText("What to limit"), "own_search_requests");
    expect(screen.queryByLabelText("Only this provider (optional)")).not.toBeInTheDocument();
    await user.type(screen.getByLabelText("Limit"), "5");
    await user.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(seen.some((s) => s.method === "POST")).toBe(true));
    expect(seen.find((s) => s.method === "POST")?.body).toMatchObject({
      provider_id: null,
      model_name: null,
    });
  });

  it("says why when the providers cannot be listed", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => jsonResponse({ error: { message: "Providers are unavailable." } }, 403)),
    );
    renderIt(<AddQuotaDialog open onClose={() => {}} />);
    await waitFor(() => expect(screen.getByText(/Providers are unavailable/)).toBeInTheDocument());
  });

  it("does not ask for providers while closed", () => {
    const seen: Seen[] = [];
    stub([], seen);
    renderIt(<AddQuotaDialog open={false} onClose={() => {}} />);
    expect(seen).toHaveLength(0);
  });

  it("cannot be added without a number", async () => {
    stub([], []);
    renderIt(<AddQuotaDialog open onClose={() => {}} />);
    expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
  });

  it("shows the server's refusal", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
        init?.method === "POST"
          ? jsonResponse({ error: { message: "At most 20 quotas of your own." } }, 422)
          : jsonResponse({ items: PROVIDERS }),
      ),
    );
    const user = userEvent.setup();
    renderIt(<AddQuotaDialog open onClose={() => {}} />);
    await user.type(screen.getByLabelText("Limit"), "5");
    await user.click(screen.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(screen.getByText(/At most 20/)).toBeInTheDocument());
  });

  it("lists a key's quotas, marks whose they are, and lets only the user's own be changed", async () => {
    const seen: Seen[] = [];
    stub([rule(), rule({ id: "r2", name: "org", self_imposed: false })], seen);
    renderIt(<KeyLimitsDialog apiKey={KEY} onClose={() => {}} />);

    await waitFor(() => expect(screen.getByText("Yours")).toBeInTheDocument());
    expect(screen.getByText("Set by an administrator")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Delete" })).toHaveLength(1);
    expect(seen[0]?.url).toContain("/api/me/keys/k1/limits");
  });

  it("adds a quota on the key", async () => {
    const seen: Seen[] = [];
    stub([], seen);
    const user = userEvent.setup();
    renderIt(<KeyLimitsDialog apiKey={KEY} onClose={() => {}} />);

    await user.click(await screen.findByRole("button", { name: "Add a quota" }));
    await user.type(screen.getByLabelText("Limit"), "9");
    await user.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(seen.some((s) => s.method === "POST")).toBe(true));
    expect(seen.find((s) => s.method === "POST")?.body).toMatchObject({ api_key_id: "k1" });
  });

  it("changes the limit and deletes a quota of the user's own", async () => {
    const seen: Seen[] = [];
    stub([], seen);
    const user = userEvent.setup();
    renderIt(<OwnQuotaActions ruleId="r1" name="mine" />);

    await user.click(screen.getByRole("button", { name: "Change limit" }));
    await user.type(screen.getByLabelText("Limit"), "7");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(seen.some((s) => s.method === "PATCH")).toBe(true));
    expect(seen.find((s) => s.method === "PATCH")).toMatchObject({
      url: "/api/me/limits/r1",
      body: { limit_value: "7" },
    });

    await user.click(screen.getByRole("button", { name: "Delete" }));
    await user.click(screen.getByRole("button", { name: "Delete quota" }));
    await waitFor(() => expect(seen.some((s) => s.method === "DELETE")).toBe(true));
    expect(seen.find((s) => s.method === "DELETE")?.url).toBe("/api/me/limits/r1");
  });
});
