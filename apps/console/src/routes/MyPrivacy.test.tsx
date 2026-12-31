import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { jsonResponse } from "../test-helpers";
import { MyPolicies, MyPrivacy, MyPrivacyTest } from "./MyPrivacy";

/** A user's own pipelines and policies, under what the administrator already set (read only). */

const rule = (id: string, name: string, mode: string) => ({
  id,
  name,
  enabled: true,
  policies: ["pol1"],
  match: "all",
  conditions: [],
  mode,
  overrides: {},
  note: null,
  action: null,
  issues: [],
});

function pipeline(id: string, name: string, owner: string | null, mode: string) {
  return {
    id,
    owner_id: owner,
    kind: "content",
    name,
    enabled: true,
    position: 0,
    who: owner ? { mode: "users", ids: [owner] } : { mode: "all", ids: [] },
    target: { mode: "all", providers: [], models: [], model_types: [] },
    rules: [rule(`r-${id}`, "Names found", mode)],
    labels: {},
    summary: [],
    created_at: "2026-11-08T10:00:00Z",
    updated_at: "2026-11-08T10:00:00Z",
  };
}

interface Seen {
  method: string;
  url: string;
  body: unknown;
}

function render_(
  element: React.ReactElement,
  seen: Seen[] = [],
  options: Record<string, unknown> = {},
  entries: unknown[] = [{ kind: "mode", name: "PERSON", regex: null }],
) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      seen.push({ method, url, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      if (url.includes("/in-force"))
        return jsonResponse({ items: [pipeline("a1", "Remote embeddings", null, "block")], total: 1, limit: 200, offset: 0 });
      if (url.includes("/api/me/privacy/pipelines?"))
        return jsonResponse({ items: [pipeline("m1", "My names rule", "me", "block")], total: 1, limit: 200, offset: 0 });
      if (url.includes("/policies") && method === "GET")
        return jsonResponse({
          items: [
            {
              id: "pol1",
              name: "My names",
              entries,
              used_by: [],
              created_at: "",
              updated_at: "",
            },
          ],
          total: 1,
          limit: 200,
          offset: 0,
        });
      if (url.endsWith("/options"))
        return jsonResponse({
          users: [],
          groups: [],
          keys: [],
          providers: [],
          models: [],
          readers: [],
          policies: [],
          own_policies: [],
          classifiers: [],
          entity_types: ["PERSON", "IBAN_CODE"],
          ner_available: true,
          ner_note: null,
          ...options,
        });
      return jsonResponse({});
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{element}</MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => vi.unstubAllGlobals());

describe("My privacy pipelines", () => {
  it("lists mine, then the administrator's pipelines read only", async () => {
    render_(<MyPrivacy />);
    expect(await screen.findByText("My names rule")).toBeInTheDocument();
    const admin = screen.getByRole("region", { name: "Set by your administrator" });
    expect(within(admin).getByText("Remote embeddings")).toBeInTheDocument();
    expect(within(admin).getByText("Read only")).toBeInTheDocument();
    // Read only: nothing here edits an administrator's pipeline.
    expect(within(admin).queryByRole("button", { name: /edit|delete|turn/i })).toBeNull();
    expect(within(admin).queryByRole("link", { name: "Edit" })).toBeNull();
  });

  it("shows mine as only for me, with edit and delete", async () => {
    render_(<MyPrivacy />);
    await screen.findByText("My names rule");
    expect(screen.getAllByText("Only me").length).toBeGreaterThan(0);
    expect(screen.getByRole("link", { name: "Edit" })).toHaveAttribute("href", "/privacy/pipelines/m1");
  });

  it("has four tabs, and marks the one shown", async () => {
    render_(<MyPolicies />);
    const nav = screen.getByRole("navigation", { name: "Privacy sections" });
    const links = within(nav).getAllByRole("link");
    expect(links.map((a) => [a.textContent, a.getAttribute("href")])).toEqual([
      ["Pipelines", "/privacy"],
      ["Policies", "/privacy/policies"],
      ["Test", "/privacy/test"],
      ["Redactions report", "/privacy/redactions"],
    ]);
    expect(within(nav).getByRole("link", { name: "Policies" })).toHaveAttribute("aria-current", "page");
  });

  it("says so when the policies could not be loaded", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({ error: { message: "No access." } }, 403)));
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <MyPolicies />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByText("No access.")).toBeInTheDocument();
    expect(screen.queryByText(/No policies of yours yet/)).not.toBeInTheDocument();
  });

  it("keeps the policies off the pipelines tab", async () => {
    render_(<MyPrivacy />);
    await screen.findByText("My names rule");
    expect(screen.queryByRole("region", { name: "My policies" })).toBeNull();
  });

  async function newPolicy(seen: Seen[] = [], options: Record<string, unknown> = {}) {
    render_(<MyPolicies />, seen, options);
    const user = userEvent.setup();
    await screen.findByText("My names");
    await user.click(screen.getByRole("button", { name: "New policy" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("What should this policy look for?")).toBeInTheDocument();
    const list = async () => {
      const input = within(dialog).getByRole("combobox", { name: "Type of data" });
      await waitFor(() => expect(input).toBeEnabled());
      await user.click(input);
      return { input, names: () => screen.queryAllByRole("option").map((o) => o.textContent) };
    };
    return { user, dialog, list };
  }

  it("edits a policy of their own with the types the administrator offers", async () => {
    const seen: Seen[] = [];
    const { user, dialog, list } = await newPolicy(seen);
    await user.type(within(dialog).getByLabelText("Name"), "Mine");
    const { names } = await list();
    expect(names()).toEqual(["Bank account (IBAN)IBAN_CODE", "Person namePERSON"]);
    await user.click(screen.getByRole("option", { name: /IBAN_CODE/ }));
    // A policy only says what to look for: what happens to it is the pipeline rule's.
    expect(within(dialog).queryByLabelText("What happens to it")).toBeNull();
    expect(
      within(dialog).getByText(
        "This policy only finds data. Add it to a pipeline to hide or block what it finds.",
      ),
    ).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Save policy" }));
    await waitFor(() => expect(seen.some((c) => c.method === "POST" && c.url.endsWith("/policies"))).toBe(true));
    expect(seen.find((c) => c.method === "POST" && c.url.endsWith("/policies"))?.body).toEqual({
      name: "Mine",
      entries: [{ kind: "mode", name: "IBAN_CODE", regex: null }],
    });
  });

  it("still lists the types when any is allowed, searchable by either name", async () => {
    const { user, list } = await newPolicy([], {
      entity_types: null,
      offered_types: ["EMAIL_ADDRESS", "IP_ADDRESS", "PERSON"],
    });
    const { input, names } = await list();
    expect(names()).toEqual(["Email addressEMAIL_ADDRESS", "IP addressIP_ADDRESS", "Person namePERSON"]);
    await user.type(input, "ip addr");
    expect(names()).toEqual(["IP addressIP_ADDRESS"]);
    await user.clear(input);
    await user.type(input, "email_");
    expect(names()).toEqual(["Email addressEMAIL_ADDRESS"]);
  });

  it("falls back to the types it knows when the service cannot be asked", async () => {
    const { list } = await newPolicy([], { entity_types: null, offered_types: null });
    const { names } = await list();
    expect(names()).toContain("Bank account (IBAN)IBAN_CODE");
    expect(names().length).toBeGreaterThan(20);
  });

  it("offers nothing allowed that the service does not find now", async () => {
    const { list } = await newPolicy([], {
      entity_types: ["IBAN_CODE", "PERSON"],
      offered_types: ["IBAN_CODE"],
    });
    const { names } = await list();
    expect(names()).toEqual(["Bank account (IBAN)IBAN_CODE"]);
  });

  it("keeps a stored type that is not in the list visible and selectable", async () => {
    render_(<MyPolicies />, [], { entity_types: ["IBAN_CODE"] }, [
      { kind: "mode", name: "OLD_TYPE", regex: null },
    ]);
    const user = userEvent.setup();
    await screen.findByText("My names");
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = await screen.findByRole("dialog");
    const input = within(dialog).getByRole("combobox", { name: "Type of data" });
    expect(input).toHaveValue("OLD_TYPE");
    await waitFor(() => expect(input).toBeEnabled());
    await user.click(input);
    expect(screen.getByRole("option", { name: "OLD_TYPE" })).toBeInTheDocument();
  });

  it("does not send an incomplete entry, and says why", async () => {
    const seen: Seen[] = [];
    const { user, dialog } = await newPolicy(seen);
    const save = within(dialog).getByRole("button", { name: "Save policy" });
    expect(within(dialog).getByRole("status")).toHaveTextContent("Give the policy a name.");
    await user.type(within(dialog).getByLabelText("Name"), "Mine");
    expect(within(dialog).getByRole("status")).toHaveTextContent("Choose a type of data.");
    expect(save).toBeDisabled();
    await user.selectOptions(within(dialog).getByLabelText("Find"), "pattern");
    expect(within(dialog).getByRole("status")).toHaveTextContent("Give the pattern a name");
    await user.type(within(dialog).getAllByLabelText("Name")[1]!, "ticket");
    expect(within(dialog).getByRole("status")).toHaveTextContent("Write the regular expression.");
    expect(save).toBeDisabled();
    await user.type(within(dialog).getByLabelText("Regular expression"), "TICKET-\\d+");
    await user.click(save);
    await waitFor(() => expect(seen.some((c) => c.method === "POST")).toBe(true));
    expect(seen.find((c) => c.method === "POST")?.body).toEqual({
      name: "Mine",
      entries: [{ kind: "pattern", name: "ticket", regex: "TICKET-\\d+" }],
    });
  });

  it("says no NER engine is installed, and offers no model types, on a pattern-only service", async () => {
    const { dialog, list } = await newPolicy([], {
      entity_types: ["IBAN_CODE"],
      ner_available: false,
      ner_note: "No NER engine is installed in the redaction service; entities need one.",
    });
    expect(await within(dialog).findByText(/No NER engine is installed in the redaction service/)).toBeInTheDocument();
    expect(within(dialog).getByRole("link", { name: "How to enable it" })).toBeInTheDocument();
    const { names } = await list();
    expect(names()).toEqual(["Bank account (IBAN)IBAN_CODE"]);
  });

  it("offers templates limited to the types the administrator allows", async () => {
    render_(<MyPolicies />, [], { entity_types: ["IBAN_CODE"], ner_available: false });
    const user = userEvent.setup();
    await screen.findByText("My names");
    await user.click(screen.getByRole("button", { name: "New policy from template" }));
    const picker = await screen.findByRole("dialog");
    expect(within(picker).getByText(/Skipped: PERSON, LOCATION, which need an NER engine/)).toBeInTheDocument();
    expect(within(picker).getAllByText(/which your administrator has not made available/).length).toBeGreaterThan(0);
    await user.click(within(picker).getByRole("button", { name: "Use the template Personal and banking data" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText("Name")).toHaveValue("Personal and banking data");
    const types = within(dialog).getAllByRole("combobox", { name: "Type of data" }) as HTMLInputElement[];
    expect(types.map((t) => t.value)).toEqual(["Bank account (IBAN)"]);
  });

  it("has no detector-profile picker in a user's policy", async () => {
    const { dialog } = await newPolicy();
    expect(within(dialog).queryByLabelText("Detector profile")).toBeNull();
  });

  it("has a test box locked to the user", async () => {
    render_(<MyPrivacyTest />);
    expect(await screen.findByText("Only me")).toBeInTheDocument();
    expect(screen.queryByLabelText("User")).toBeNull();
  });
});
