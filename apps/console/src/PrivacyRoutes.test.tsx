import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";

/** Old Redaction and Privacy routing links keep working; Privacy is one area with five tabs (Pipelines, Redaction policies, Classifiers, Redaction service, Test). */

function Where() {
  const loc = useLocation();
  return <p data-testid="where">{loc.pathname + loc.search + loc.hash}</p>;
}

const ME = {
  id: "u1",
  email: "admin@example.org",
  display_name: "Admin",
  is_admin: true,
  groups: [],
  default_billing_group: null,
  issuer: "local",
  has_password: true,
  capabilities: { code_agents: true, api_keys: true, local_connectors: true, byok: false, console: true },
  chat_enabled: true,
  chat_url: "https://chat.example.org",
};

/** Just enough of the redaction status for the tabs to draw. */
const STATUS = {
  engine: "noop",
  enabled: false,
  installed_engines: ["noop"],
  engines: [],
  warnings: [],
  service: null,
  activity: { window_seconds: 86400, requests: 0, requests_redacted: 0, entities_redacted: 0, engines: [] },
};

function go(path: string) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const body = url.endsWith("/api/me")
        ? ME
        : url.endsWith("/api/admin/redaction")
          ? STATUS
          : url.endsWith("/api/admin/privacy/engines")
            ? { reachable: false, detail: "", pattern_entities: [], engines: [] }
            : { items: [], total: 0, limit: 50, offset: 0 };
      return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <App />
        <Where />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => vi.unstubAllGlobals());

describe("Privacy routes", () => {
  it.each([
    // A redaction rule is now a policy under the same id, so an old link lands on the same thing.
    ["/admin/redaction", "/admin/privacy/policies"],
    ["/admin/redaction/rules/abc", "/admin/privacy/policies/abc"],
    ["/admin/redaction/rules/new", "/admin/privacy/policies/new"],
    ["/admin/privacy/hidden", "/admin/privacy/policies"],
    ["/admin/privacy/hidden/rules/abc", "/admin/privacy/policies/abc"],
    ["/admin/privacy/rules/abc", "/admin/privacy"],
    ["/admin/privacy/profiles", "/admin/privacy/detectors"],
    ["/admin/privacy/service", "/admin/privacy/detectors"],
    ["/admin/privacy/anything-else", "/admin/privacy"],
  ])("redirects %s to %s", async (from, to) => {
    go(from);
    await vi.waitFor(() => expect(screen.getByTestId("where").textContent).toBe(to));
  });
});

describe("A user's Privacy routes", () => {
  it("keeps the old redactions address, with its query and hash", async () => {
    go("/redactions?request_id=req-1&x=a%20b#top");
    await vi.waitFor(() =>
      expect(screen.getByTestId("where").textContent).toBe(
        "/privacy/redactions?request_id=req-1&x=a%20b#top",
      ),
    );
  });

  it.each(["/privacy", "/privacy/policies", "/privacy/test", "/privacy/redactions"])(
    "marks Privacy in the sidebar on %s",
    async (path) => {
      go(path);
      const nav = await screen.findByRole("navigation", { name: "Sections" });
      expect(within(nav).getByRole("link", { name: "Privacy" })).toHaveAttribute("aria-current", "page");
      expect(within(nav).queryByRole("link", { name: "Redactions" })).toBeNull();
    },
  );
});
