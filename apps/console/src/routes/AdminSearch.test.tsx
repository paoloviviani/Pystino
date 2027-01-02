import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement } from "react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type {
  AdminAlias,
  AdminGroup,
  AdminModel,
  AdminProvider,
  ProviderPlugin,
  SearchPrice,
} from "../lib/types";
import { jsonResponse, chooseRowAction } from "../test-helpers";
import { AdminSearch } from "./AdminSearch";

/**
 * "Who searches with what": one row per group, one choice per group, and the
 * other backends it may name itself. The tests hold what an administrator has
 * to be able to trust: the current choice is shown even when it is in a bad
 * state, the choice is sent verbatim, and a refusal arrives as its sentence.
 * The backend dialog is held here too: where a vendor documents more than one
 * host, the form offers exactly those as a choice and never invents a URL, and
 * an endpoint the vendor does not document is kept rather than silently moved.
 */

function backend(overrides: Partial<AdminProvider> = {}): AdminProvider {
  return {
    id: "p1",
    name: "linkup",
    description: null,
    base_url: "https://api.linkup.so/v1",
    api_key_hint: "luk_…1",
    has_api_key: true,
    extra_headers: {},
    is_active: true,
    prefix: "",
    plugin: "linkup",
    kind: "search",
    plugin_kind: "search",
    billing_mode: "own_prices",
    catalogue_id: null,
    catalogue: null,
    catalogue_missing: false,
    unpriced_model_count: 0,
    out_of_credit_at: null,
    model_count: 1,
    created_at: "2026-09-01T00:00:00Z",
    updated_at: "2026-09-01T00:00:00Z",
    ...overrides,
  };
}

function tier(overrides: Partial<AdminModel> = {}): AdminModel {
  return {
    default_reasoning_effort: null,
    reasoning_efforts: null,
    provider_self_hosted: false,
    provider_syncs_metadata: false,
    id: "m-linkup",
    name: "linkup",
    upstream_model: "search",
    provider_id: "p1",
    provider_name: "linkup",
    provider_is_active: true,
    provider_out_of_credit_at: null,
    provider_kind: "search",
    kind: "search",
    display_name: null,
    description: null,
    is_active: true,
    is_public: false,
    context_window: null,
    max_output_tokens: null,
    max_input_tokens: null,
    input_modalities: [],
    output_modalities: [],
    supported_features: [],
    created_at: "2026-09-01T00:00:00Z",
    current_price: null,
    granted_to: ["cerea"],
    granted_to_users: [],
    aliases_pointing_here: [],
    ...overrides,
  };
}

function group(overrides: Partial<AdminGroup> = {}): AdminGroup {
  return {
    id: "g-cerea",
    name: "cerea",
    description: null,
    source: "manual",
    is_active: true,
    code_agents_allowed: false,
    api_keys_allowed: false,
    local_connectors_allowed: false,
    byok_allowed: false,
    console_allowed: true,
    member_count: 3,
    models: ["linkup"],
            aliases: [],
    search_backend: "linkup",
    ...overrides,
  };
}

const PLUGINS: ProviderPlugin[] = [
  {
    self_hosted: false,
    name: "linkup",
    label: "Linkup (web search)",
    description: "Linkup",
    kind: "search",
    protocol: "openai",
    billing_modes: ["own_prices"],
    default_base_url: "https://api.linkup.so/v1",
    base_url_options: [],
    is_default: false,
    supports_decisions: false,
    offers_search_models: false,
    reads_generic_list: false,
    takes_thinking_field: false,
    requires_api_key: true,
  },
  {
    self_hosted: false,
    name: "exa",
    label: "Exa (web search)",
    description: "Exa",
    kind: "search",
    protocol: "openai",
    billing_modes: ["own_prices"],
    default_base_url: "https://api.exa.ai",
    base_url_options: [],
    is_default: false,
    supports_decisions: false,
    offers_search_models: false,
    reads_generic_list: false,
    takes_thinking_field: false,
    requires_api_key: true,
  },
  {
    self_hosted: false,
    name: "jina",
    label: "Jina (web search)",
    description: "Jina",
    kind: "search",
    protocol: "openai",
    billing_modes: ["own_prices"],
    default_base_url: "https://s.jina.ai",
    base_url_options: [
      { url: "https://s.jina.ai", label: "s.jina.ai — global (default)" },
      { url: "https://eu.s.jina.ai", label: "eu.s.jina.ai — all processing stays in the EU" },
    ],
    is_default: false,
    supports_decisions: false,
    offers_search_models: false,
    reads_generic_list: false,
    takes_thinking_field: false,
    requires_api_key: true,
  },
  {
    self_hosted: false,
    name: "duckduckgo",
    label: "DuckDuckGo (web search)",
    description:
      "A keyless web-search backend. Experimental: scrapes DuckDuckGo's non-JS HTML page, " +
      "whose structure can change without notice, and automated or datacenter use can be " +
      "answered with a bot challenge instead of results.",
    kind: "search",
    protocol: "openai",
    billing_modes: ["own_prices"],
    default_base_url: "https://html.duckduckgo.com",
    base_url_options: [],
    requires_api_key: false,
    is_default: false,
    supports_decisions: false,
    offers_search_models: false,
    reads_generic_list: false,
    takes_thinking_field: false,
  },
];

function alias(overrides: Partial<AdminAlias> = {}): AdminAlias {
  return {
    id: "a-web",
    name: "web",
    kind: "search",
    is_active: true,
    status: "available",
    granted_to: [],
    ...overrides,
  } as AdminAlias;
}

interface PolicyCalls {
  set: { groupId: string; body: unknown }[];
}

const EXA = { id: "m-exa", name: "exa", provider_id: "p2", provider_name: "exa" };
const TIERS = [tier(), tier({ ...EXA, granted_to: [] })];

interface Writes {
  captured: { url: string; method: string; body: unknown }[];
}

/** GET counters, for asserting that a mutation invalidates what it changed. */
interface Counts {
  providers: number;
  models: number;
  groups: number;
}

function searchRoutes(
  calls: PolicyCalls = { set: [] },
  options: {
    failPolicyWith?: { status: number; message: string };
    cereaBackend?: string | null;
    writes?: Writes;
    providers?: AdminProvider[];
    counts?: Counts;
    deleteResult?: unknown;
    failDeleteWith?: { status: number; message: string };
    searchPrices?: SearchPrice[];
    tiers?: AdminModel[];
    groups?: AdminGroup[];
    failAccessWith?: { status: number; message: string };
    aliases?: AdminAlias[];
    /** Holds every PUT of a choice or a grant until it resolves. */
    hold?: Promise<void>;
    urls?: string[];
  } = {},
) {
  const {
    failPolicyWith,
    cereaBackend = "linkup",
    writes,
    providers,
    counts,
    deleteResult,
    failDeleteWith,
    searchPrices = [],
    tiers = TIERS,
    groups,
    failAccessWith,
    aliases = [],
    hold,
    urls,
  } = options;
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    urls?.push(url);
    if (method !== "GET") await hold;

    // A plain list, not a page: `jsonResponse` would wrap an array in one.
    if (url.includes("/api/admin/aliases")) return new Response(JSON.stringify(aliases));
    if (url.includes("/api/admin/search-prices")) {
      if (method === "POST") {
        writes?.captured.push({ url, method, body: JSON.parse(String(init?.body)) });
        return jsonResponse({ ...searchPrices[0], id: "sp-new" }, 201);
      }
      return jsonResponse({
        items: searchPrices,
        total: searchPrices.length,
        limit: 200,
        offset: 0,
      });
    }

    if (url.includes("/api/admin/provider-plugins"))
      return new Response(JSON.stringify(PLUGINS), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    if (url.includes("/api/admin/providers")) {
      if (method === "DELETE") {
        writes?.captured.push({ url, method, body: null });
        if (failDeleteWith) {
          return new Response(
            JSON.stringify({ error: { message: failDeleteWith.message } }),
            { status: failDeleteWith.status },
          );
        }
        return jsonResponse(deleteResult ?? { tiers_deleted: 1, cleared_groups: ["cerea"] });
      }
      if (method === "POST" || method === "PATCH") {
        writes?.captured.push({ url, method, body: JSON.parse(String(init?.body)) });
        return jsonResponse({ id: "p-new" });
      }
      if (counts) counts.providers += 1;
      return jsonResponse({
        items: providers ?? [
          backend(),
          backend({ id: "p2", name: "exa", plugin: "exa", base_url: "https://api.exa.ai" }),
        ],
        total: providers?.length ?? 2,
        limit: 200,
        offset: 0,
      });
    }
    if (url.includes("/api/admin/models")) {
      if (counts) counts.models += 1;
      return jsonResponse({ items: tiers, total: tiers.length, limit: 200, offset: 0 });
    }
    if (/\/api\/admin\/groups\/[^/]+\/models\//.test(url)) {
      if (failAccessWith) {
        return jsonResponse({ error: { message: failAccessWith.message } }, failAccessWith.status);
      }
      writes?.captured.push({ url, method, body: null });
      return new Response(null, { status: 204 });
    }
    if (url.includes("/api/admin/groups/") && url.endsWith("/search-backend") && method === "PUT") {
      const body = JSON.parse(String(init?.body));
      if (failPolicyWith) {
        return new Response(
          JSON.stringify({ error: { message: failPolicyWith.message } }),
          { status: failPolicyWith.status },
        );
      }
      calls.set.push({ groupId: url.split("/").at(-2) ?? "", body });
      return new Response(null, { status: 204 });
    }
    if (url.includes("/api/admin/groups")) {
      if (counts) counts.groups += 1;
      const items = groups ?? [
        group({ search_backend: cereaBackend }),
        group({ id: "g-other", name: "other", models: [], aliases: [], search_backend: null }),
      ];
      return jsonResponse({ items, total: items.length, limit: 200, offset: 0 });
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

afterEach(() => {
  vi.unstubAllGlobals();
});

const options = (select: HTMLElement) =>
  [...(select as HTMLSelectElement).options].map((o) => o.text);

const selectFor = async (name: string) =>
  (await screen.findByLabelText(`Search backend for ${name}`)) as HTMLSelectElement;

const rowOf = (name: string) => screen.getByRole("row", { name: new RegExp(`^${name}`) });

describe("AdminSearch who searches with what", () => {
  it("offers Off and the backends, with the group's choice selected", async () => {
    vi.stubGlobal("fetch", searchRoutes());
    renderScreen(<AdminSearch />);

    const select = await selectFor("cerea");
    expect(options(select)).toEqual(["Off", "linkup", "exa"]);
    expect(select.value).toBe("m-linkup");
    expect((await selectFor("other")).value).toBe("");
    // The row names the group already: the label is for screen readers only.
    const label = document.querySelector(`label[for="${select.id}"]`);
    expect(label?.className).toContain("sr-only");
  });

  it("does not offer an inactive backend unless it is the current choice", async () => {
    vi.stubGlobal(
      "fetch",
      searchRoutes(
        { set: [] },
        {
          tiers: [
            tier({ is_active: false }),
            tier({ ...EXA, granted_to: [], provider_is_active: false }),
          ],
        },
      ),
    );
    renderScreen(<AdminSearch />);

    expect(options(await selectFor("cerea"))).toEqual(["Off", "linkup"]);
    expect(options(await selectFor("other"))).toEqual(["Off"]);
  });

  it("shows the current choice even when its grant is missing", async () => {
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { tiers: [tier({ granted_to: [] })] }));
    renderScreen(<AdminSearch />);
    expect((await selectFor("cerea")).value).toBe("m-linkup");
  });

  it("shows a current choice that is not in the model list, by name", async () => {
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { cereaBackend: "web" }));
    renderScreen(<AdminSearch />);
    const select = await selectFor("cerea");
    expect(select.selectedOptions[0]?.text).toBe("web");
  });

  it("sends the chosen backend id, and refetches models and groups", async () => {
    const calls: PolicyCalls = { set: [] };
    const counts: Counts = { providers: 0, models: 0, groups: 0 };
    vi.stubGlobal("fetch", searchRoutes(calls, { counts }));
    const user = userEvent.setup();
    renderScreen(<AdminSearch />);

    const select = await selectFor("other");
    const before = { ...counts };
    await user.selectOptions(select, "m-exa");

    await waitFor(() =>
      expect(calls.set).toEqual([{ groupId: "g-other", body: { model_id: "m-exa" } }]),
    );
    await waitFor(() => expect(counts.models).toBeGreaterThan(before.models));
    await waitFor(() => expect(counts.groups).toBeGreaterThan(before.groups));
  });

  it("sends null for Off", async () => {
    const calls: PolicyCalls = { set: [] };
    vi.stubGlobal("fetch", searchRoutes(calls));
    const user = userEvent.setup();
    renderScreen(<AdminSearch />);

    await user.selectOptions(await selectFor("cerea"), "");

    await waitFor(() =>
      expect(calls.set).toEqual([{ groupId: "g-cerea", body: { model_id: null } }]),
    );
  });

  it("shows a server refusal as its sentence", async () => {
    const message = "'exa' is a chat model, not a search backend.";
    vi.stubGlobal(
      "fetch",
      searchRoutes({ set: [] }, { failPolicyWith: { status: 400, message } }),
    );
    const user = userEvent.setup();
    renderScreen(<AdminSearch />);

    await user.selectOptions(await selectFor("cerea"), "m-exa");
    await screen.findByText(message);
  });

  it("folds the other backends behind Change and saves a tick at once", async () => {
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { writes }));
    const user = userEvent.setup();
    renderScreen(<AdminSearch />);
    await selectFor("cerea");

    expect(within(rowOf("cerea")).getByText("None")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Change also allowed for cerea" }));
    const chips = within(screen.getByRole("group", { name: "Also allowed for cerea" }));
    // The default is not "also" allowed: only the other backends.
    expect(chips.queryByRole("checkbox", { name: "linkup" })).toBeNull();
    await user.click(chips.getByRole("checkbox", { name: "exa" }));

    await waitFor(() =>
      expect(writes.captured).toEqual([
        { url: "/api/admin/groups/g-cerea/models/m-exa", method: "PUT", body: null },
      ]),
    );
  });

  it("names the other grants, and unticking revokes one", async () => {
    const writes: Writes = { captured: [] };
    vi.stubGlobal(
      "fetch",
      searchRoutes({ set: [] }, { writes, tiers: [tier(), tier(EXA)] }),
    );
    const user = userEvent.setup();
    renderScreen(<AdminSearch />);
    await selectFor("cerea");

    expect(within(rowOf("cerea")).getByText("exa", { selector: "span" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Change also allowed for cerea" }));
    await user.click(screen.getByRole("checkbox", { name: "exa" }));

    await waitFor(() => expect(writes.captured[0]?.method).toBe("DELETE"));
  });

  it("shows a refused tick as the server's sentence", async () => {
    const message = "No model with id m-exa.";
    vi.stubGlobal(
      "fetch",
      searchRoutes({ set: [] }, { failAccessWith: { status: 404, message } }),
    );
    const user = userEvent.setup();
    renderScreen(<AdminSearch />);
    await selectFor("cerea");

    await user.click(screen.getByRole("button", { name: "Change also allowed for cerea" }));
    await user.click(screen.getByRole("checkbox", { name: "exa" }));
    await screen.findByText(message);
  });

  it("says that a group switched Off with other grants must name a backend", async () => {
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { cereaBackend: null }));
    renderScreen(<AdminSearch />);
    await selectFor("cerea");

    const text = "Only requests that name a backend can search.";
    expect(within(rowOf("cerea")).getByText(text)).toBeInTheDocument();
    expect(within(rowOf("other")).queryByText(text)).toBeNull();
  });

  it("leaves Also allowed out with one backend and no extra grant", async () => {
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { tiers: [tier()] }));
    renderScreen(<AdminSearch />);
    await selectFor("cerea");

    expect(screen.queryByRole("columnheader", { name: "Also allowed" })).toBeNull();
    expect(screen.queryByText(/programs that ask for another backend/)).toBeNull();
  });

  it("keeps Also allowed with one backend while somebody has an extra grant", async () => {
    vi.stubGlobal(
      "fetch",
      searchRoutes({ set: [] }, { tiers: [tier()], cereaBackend: null }),
    );
    renderScreen(<AdminSearch />);
    await selectFor("cerea");

    expect(screen.getByRole("columnheader", { name: "Also allowed" })).toBeInTheDocument();
  });

  it("offers search aliases as choices and as chips", async () => {
    const calls: PolicyCalls = { set: [] };
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes(calls, { writes, aliases: [alias()] }));
    const user = userEvent.setup();
    renderScreen(<AdminSearch />);

    const select = await selectFor("cerea");
    expect(options(select)).toEqual(["Off", "linkup", "exa", "web"]);
    await user.click(screen.getByRole("button", { name: "Change also allowed for cerea" }));
    await user.click(screen.getByRole("checkbox", { name: "web" }));
    await waitFor(() =>
      expect(writes.captured[0]?.url).toBe("/api/admin/groups/g-cerea/models/a-web"),
    );
    await waitFor(() => expect(select.getAttribute("aria-disabled")).toBe("false"));
    await user.selectOptions(select, "a-web");
    await waitFor(() =>
      expect(calls.set).toEqual([{ groupId: "g-cerea", body: { model_id: "a-web" } }]),
    );
  });

  it("offers an unavailable alias only where it is current or granted", async () => {
    const broken = alias({ status: "unavailable" });
    vi.stubGlobal(
      "fetch",
      searchRoutes(
        { set: [] },
        {
          aliases: [broken],
          groups: [
            group({ search_backend: "web" }),
            group({ id: "g-other", name: "other", search_backend: null }),
          ],
        },
      ),
    );
    renderScreen(<AdminSearch />);

    const current = await selectFor("cerea");
    expect(current.value).toBe("a-web");
    expect(options(await selectFor("other"))).toEqual(["Off", "linkup", "exa"]);
  });

  it("keeps focus while saving, and ignores further changes until it is done", async () => {
    const calls: PolicyCalls = { set: [] };
    let release = () => {};
    const hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    vi.stubGlobal("fetch", searchRoutes(calls, { hold }));
    const user = userEvent.setup();
    renderScreen(<AdminSearch />);

    const select = await selectFor("other");
    await user.selectOptions(select, "m-exa");
    expect(select).not.toBeDisabled();
    expect(select).toHaveFocus();
    expect(select.getAttribute("aria-disabled")).toBe("true");
    expect(select.value).toBe("m-exa");
    await user.selectOptions(select, "m-linkup");
    expect(select.value).toBe("m-exa");

    release();
    await waitFor(() => expect(select.getAttribute("aria-disabled")).toBe("false"));
    expect(calls.set).toEqual([{ groupId: "g-other", body: { model_id: "m-exa" } }]);
  });

  it("asks only for search models, as many as one page holds", async () => {
    const urls: string[] = [];
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { urls }));
    renderScreen(<AdminSearch />);
    await selectFor("cerea");

    const asked = urls.filter((url) => url.startsWith("/api/admin/models?"));
    expect(asked.length).toBeGreaterThan(0);
    for (const url of asked) {
      expect(url).toContain("kind=search");
      expect(url).toContain("limit=200");
    }
  });

  it("keeps the endpoint name inside the folded How it works section", async () => {
    vi.stubGlobal("fetch", searchRoutes());
    renderScreen(<AdminSearch />);
    await screen.findByLabelText("Search backend for cerea");
    const hits = screen.getAllByText((_, el) => el?.tagName === "CODE" && el.textContent === "POST /v1/search");
    expect(hits.length).toBeGreaterThan(0);
    for (const hit of hits) expect(hit.closest("details")).not.toBeNull();
  });

  it("shows only the backend list and its Add button until a backend exists", async () => {
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { providers: [] }));
    renderScreen(<AdminSearch />);
    expect(await screen.findByRole("button", { name: "Add backend" })).toBeInTheDocument();
    expect(screen.queryByText("Who searches with what")).toBeNull();
  });
});

describe("AdminSearch backend dialog", () => {
  it("offers a vendor's documented hosts as a choice, default first", async () => {
    // The constrained form of the choice: two documented values, labelled —
    // not a free-text URL field that invites a typo no listing would catch.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal("fetch", searchRoutes());
    renderScreen(<AdminSearch />);

    await user.click(await screen.findByRole("button", { name: "Add backend" }));
    const dialog = within(await screen.findByRole("dialog"));
    await user.selectOptions(dialog.getByLabelText("Vendor"), "jina");

    const endpoint = dialog.getByLabelText("Endpoint") as HTMLSelectElement;
    const texts = [...endpoint.options].map((option) => option.text);
    expect(texts).toEqual([
      "s.jina.ai — global (default)",
      "eu.s.jina.ai — all processing stays in the EU",
    ]);
    expect(endpoint.value).toBe("https://s.jina.ai");
  });

  it("sends the chosen documented host on create", async () => {
    const user = userEvent.setup({ delay: null });
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { writes }));
    renderScreen(<AdminSearch />);

    await user.click(await screen.findByRole("button", { name: "Add backend" }));
    const dialog = within(await screen.findByRole("dialog"));
    await user.selectOptions(dialog.getByLabelText("Vendor"), "jina");
    await user.type(dialog.getByLabelText("API key"), "jina-key-1");
    await user.selectOptions(dialog.getByLabelText("Endpoint"), "https://eu.s.jina.ai");
    await user.click(dialog.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(writes.captured.length).toBeGreaterThan(0));
    const body = writes.captured[0]?.body as Record<string, unknown>;
    expect(body.base_url).toBe("https://eu.s.jina.ai");
    expect(body.plugin).toBe("jina");
    expect(body.kind).toBe("search");
  });

  it("offers no endpoint choice where the vendor documents one host", async () => {
    const user = userEvent.setup({ delay: null });
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { writes }));
    renderScreen(<AdminSearch />);

    await user.click(await screen.findByRole("button", { name: "Add backend" }));
    const dialog = within(await screen.findByRole("dialog"));
    await user.selectOptions(dialog.getByLabelText("Vendor"), "linkup");
    await user.type(dialog.getByLabelText("API key"), "luk-key-1");
    await user.click(dialog.getByRole("button", { name: "Add" }));

    expect(dialog.queryByLabelText("Endpoint")).not.toBeInTheDocument();
    await waitFor(() => expect(writes.captured.length).toBeGreaterThan(0));
    const body = writes.captured[0]?.body as Record<string, unknown>;
    // No URL sent: the plugin's default is the whole answer, and sending
    // nothing is what applies it.
    expect("base_url" in body).toBe(false);
  });

  it("does not carry the previous vendor's URL to the next one", async () => {
    // Pick Jina, then switch to Linkup: the endpoint field empties, because a
    // Jina host stored on a Linkup backend would be a configuration that
    // looks right and searches the wrong vendor.
    const user = userEvent.setup({ delay: null });
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { writes }));
    renderScreen(<AdminSearch />);

    await user.click(await screen.findByRole("button", { name: "Add backend" }));
    const dialog = within(await screen.findByRole("dialog"));
    await user.selectOptions(dialog.getByLabelText("Vendor"), "jina");
    await user.selectOptions(dialog.getByLabelText("Vendor"), "linkup");
    await user.type(dialog.getByLabelText("API key"), "luk-key-1");
    await user.click(dialog.getByRole("button", { name: "Add" }));

    expect(dialog.queryByLabelText("Endpoint")).not.toBeInTheDocument();
    await waitFor(() => expect(writes.captured.length).toBeGreaterThan(0));
    expect("base_url" in (writes.captured[0]?.body as Record<string, unknown>)).toBe(false);
  });

  it("a keyless vendor shows no key field and creates without a credential", async () => {
    // Keyless means no key UI, not an optional one: for DuckDuckGo the field
    // is absent from the screen, no validation mentions a key, and the create
    // body carries no api_key at all.
    const user = userEvent.setup({ delay: null });
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { writes }));
    renderScreen(<AdminSearch />);

    await user.click(await screen.findByRole("button", { name: "Add backend" }));
    const dialog = within(await screen.findByRole("dialog"));
    await user.selectOptions(dialog.getByLabelText("Vendor"), "duckduckgo");

    expect(dialog.queryByLabelText("API key")).not.toBeInTheDocument();
    const add = dialog.getByRole("button", { name: "Add" });
    expect(add).toBeEnabled();
    await user.click(add);

    await waitFor(() => expect(writes.captured.length).toBeGreaterThan(0));
    const body = writes.captured[0]?.body as Record<string, unknown>;
    expect("api_key" in body).toBe(false);
    expect(body.plugin).toBe("duckduckgo");
    expect(body.kind).toBe("search");
    expect("base_url" in body).toBe(false);
  });

  it("the key field returns when a keyed vendor is chosen after a keyless one", async () => {
    // The absence is per-vendor, not per-dialog: switching DuckDuckGo → Jina
    // renders the field again and it is required before Add enables.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal("fetch", searchRoutes());
    renderScreen(<AdminSearch />);

    await user.click(await screen.findByRole("button", { name: "Add backend" }));
    const dialog = within(await screen.findByRole("dialog"));
    await user.selectOptions(dialog.getByLabelText("Vendor"), "duckduckgo");
    expect(dialog.queryByLabelText("API key")).not.toBeInTheDocument();

    await user.selectOptions(dialog.getByLabelText("Vendor"), "jina");
    expect(dialog.getByLabelText("API key")).toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Add" })).toBeDisabled();
  });

  it("a key typed for one vendor never reaches the next", async () => {
    // Type a Jina key, switch to DuckDuckGo, submit: the create body carries
    // no api_key, because a credential sent to a vendor that never asked for
    // one would leak a secret to a third party.
    const user = userEvent.setup({ delay: null });
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { writes }));
    renderScreen(<AdminSearch />);

    await user.click(await screen.findByRole("button", { name: "Add backend" }));
    const dialog = within(await screen.findByRole("dialog"));
    await user.selectOptions(dialog.getByLabelText("Vendor"), "jina");
    await user.type(dialog.getByLabelText("API key"), "jina-key-1");
    await user.selectOptions(dialog.getByLabelText("Vendor"), "duckduckgo");
    await user.click(dialog.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(writes.captured.length).toBeGreaterThan(0));
    expect("api_key" in (writes.captured[0]?.body as Record<string, unknown>)).toBe(false);
  });

  it("editing preselects the stored host and sends the switch", async () => {
    const user = userEvent.setup({ delay: null });
    const writes: Writes = { captured: [] };
    vi.stubGlobal(
      "fetch",
      searchRoutes(
        { set: [] },
        {
          writes,
          providers: [backend({ name: "jina", plugin: "jina", base_url: "https://s.jina.ai" })],
        },
      ),
    );
    renderScreen(<AdminSearch />);

    // The name appears in the backends table and in the price table.
    await waitFor(() => expect(screen.getAllByText("jina").length).toBeGreaterThan(0));
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = within(await screen.findByRole("dialog"));
    const endpoint = dialog.getByLabelText("Endpoint") as HTMLSelectElement;
    expect(endpoint.value).toBe("https://s.jina.ai");

    await user.selectOptions(endpoint, "https://eu.s.jina.ai");
    await user.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes.captured.length).toBeGreaterThan(0));
    expect(writes.captured[0]?.method).toBe("PATCH");
    expect((writes.captured[0]?.body as Record<string, unknown>).base_url).toBe(
      "https://eu.s.jina.ai",
    );
  });

  it("keeps an endpoint the vendor does not document rather than moving it", async () => {
    // A URL the operator set by hand — a proxy — is not the plugin's choice
    // to overwrite: it stays on the screen, preselected, and an edit that
    // changes nothing stays unsavable, so no unrelated save can silently
    // move the host either way.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      searchRoutes(
        { set: [] },
        {
          providers: [
            backend({
              name: "jina",
              plugin: "jina",
              base_url: "https://jina.internal.test",
            }),
          ],
        },
      ),
    );
    renderScreen(<AdminSearch />);

    // The name appears in the backends table and in the price table.
    await waitFor(() => expect(screen.getAllByText("jina").length).toBeGreaterThan(0));
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = within(await screen.findByRole("dialog"));
    const endpoint = dialog.getByLabelText("Endpoint") as HTMLSelectElement;
    expect(endpoint.value).toBe("https://jina.internal.test");
    expect(screen.getByRole("option", { name: "https://jina.internal.test" })).toBeTruthy();

    const save = dialog.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await user.selectOptions(endpoint, "https://eu.s.jina.ai");
    expect(save).toBeEnabled();
    await user.selectOptions(endpoint, "https://jina.internal.test");
    expect(save).toBeDisabled();
  });
});

describe("AdminSearch backend deletion", () => {
  it("the confirm dialog says what the cascade takes with it", async () => {
    // One tier behind the mock backend: the copy must name the count, the
    // groups' lost policy, and the ledger's immunity — the three facts an
    // administrator needs before committing to an irreversible delete.
    // A single-backend listing, so the row buttons are unambiguous.
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { providers: [backend()] }));
    const user = userEvent.setup({ delay: null });
    renderScreen(<AdminSearch />);

    await chooseRowAction(user, "Delete");
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText("Delete linkup")).toBeInTheDocument();
    expect(dialog.getByText(/Removes the backend and its 1 tier/)).toBeInTheDocument();
    expect(dialog.getByText(/switched to Off/)).toBeInTheDocument();
    expect(dialog.getByText(/Recorded spend is unaffected/)).toBeInTheDocument();
  });

  it("cancelling deletes nothing", async () => {
    // The dialog is the safety, so the test holds that the safety works:
    // no DELETE leaves the browser unless "Delete permanently" is pressed.
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { writes, providers: [backend()] }));
    const user = userEvent.setup({ delay: null });
    renderScreen(<AdminSearch />);

    await chooseRowAction(user, "Delete");
    const dialog = within(await screen.findByRole("dialog"));
    await user.click(dialog.getByRole("button", { name: "Cancel" }));

    expect(writes.captured).toEqual([]);
  });

  it("confirming sends DELETE to the backend and closes the dialog", async () => {
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes({ set: [] }, { writes, providers: [backend()] }));
    const user = userEvent.setup({ delay: null });
    renderScreen(<AdminSearch />);

    await chooseRowAction(user, "Delete");
    const dialog = within(await screen.findByRole("dialog"));
    await user.click(dialog.getByRole("button", { name: "Delete permanently" }));

    await waitFor(() => {
      const deletion = writes.captured.find((entry) => entry.method === "DELETE");
      expect(deletion?.url).toContain("/api/admin/providers/p1");
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });

  it("a successful delete refetches the backends, the tiers and the groups", async () => {
    // The cascade changes three listings at once — the backend row, the tiers
    // it took, and the groups whose policy it cleared — so the hook
    // invalidates all three; if one were missed its screen would show a
    // backend that no longer exists, which reads as a gateway bug.
    const writes: Writes = { captured: [] };
    const counts: Counts = { providers: 0, models: 0, groups: 0 };
    vi.stubGlobal(
      "fetch",
      searchRoutes({ set: [] }, { writes, counts, providers: [backend()] }),
    );
    const user = userEvent.setup({ delay: null });
    renderScreen(<AdminSearch />);

    // Loaded, so the initial fetches are counted before the mutation runs.
    await screen.findByRole("button", { name: /^Actions for / });
    const providersBefore = counts.providers;
    const modelsBefore = counts.models;
    const groupsBefore = counts.groups;
    expect(providersBefore).toBeGreaterThan(0);

    await chooseRowAction(user, "Delete");
    const dialog = within(await screen.findByRole("dialog"));
    await user.click(dialog.getByRole("button", { name: "Delete permanently" }));

    await waitFor(() => expect(counts.providers).toBeGreaterThan(providersBefore));
    await waitFor(() => expect(counts.models).toBeGreaterThan(modelsBefore));
    await waitFor(() => expect(counts.groups).toBeGreaterThan(groupsBefore));
  });

  it("a failed delete keeps the dialog open with the server's sentence", async () => {
    vi.stubGlobal(
      "fetch",
      searchRoutes(
        { set: [] },
        {
          providers: [backend()],
          failDeleteWith: { status: 404, message: "No provider with id p1." },
        },
      ),
    );
    const user = userEvent.setup({ delay: null });
    renderScreen(<AdminSearch />);

    await chooseRowAction(user, "Delete");
    const dialog = within(await screen.findByRole("dialog"));
    await user.click(dialog.getByRole("button", { name: "Delete permanently" }));

    await screen.findByText("No provider with id p1.");
    // The dialog stays open: the delete did not happen, and closing it would
    // read as if it had.
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});

function searchPrice(overrides: Partial<SearchPrice> = {}): SearchPrice {
  return {
    id: "sp1",
    backend: "linkup",
    tier: null,
    per_request: "0.007000000000",
    currency: "EUR",
    effective_from: "2026-10-01T00:00:00Z",
    source: "manual",
    in_force: true,
    ...overrides,
  };
}

describe("AdminSearch price per request", () => {
  it("shows a backend with no price as unpriced, not as free", async () => {
    vi.stubGlobal("fetch", searchRoutes());
    renderScreen(<AdminSearch />);

    // One per backend: neither linkup nor exa has a price.
    expect(await screen.findAllByText("Unpriced")).toHaveLength(2);
    expect(screen.queryByText("Billed out of band")).toBeNull();
  });

  it("shows a price of 0 as billed out of band, which is not unpriced", async () => {
    vi.stubGlobal(
      "fetch",
      searchRoutes(undefined, { searchPrices: [searchPrice({ per_request: "0.000000000000" })] }),
    );
    renderScreen(<AdminSearch />);

    // linkup carries the zero price and is the only backend still pricing as
    // "out of band"; exa, with no row, stays unpriced.
    expect(await screen.findAllByText("Billed out of band")).not.toHaveLength(0);
    expect(screen.getAllByText("Unpriced")).toHaveLength(1);
  });

  it("shows the price in force and its history", async () => {
    vi.stubGlobal(
      "fetch",
      searchRoutes(undefined, {
        searchPrices: [
          searchPrice({ id: "new", per_request: "0.010000000000", effective_from: "2026-10-20T00:00:00Z" }),
          searchPrice({ id: "old", in_force: false, effective_from: "2026-10-01T00:00:00Z" }),
        ],
      }),
    );
    renderScreen(<AdminSearch />);

    expect(await screen.findByText("In force")).toBeTruthy();
    expect(screen.getByText("Superseded")).toBeTruthy();
    // The current price is on the backend's row, the old one only in history.
    expect(screen.getAllByText("€0.01").length).toBeGreaterThan(0);
  });

  it("sets a price per request for the chosen backend", async () => {
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes(undefined, { writes, searchPrices: [searchPrice()] }));
    const user = userEvent.setup();
    renderScreen(<AdminSearch />);

    const buttons = await screen.findAllByRole("button", { name: "Set price" });
    await user.click(buttons[0]!);
    const dialog = await screen.findByRole("dialog");
    await user.type(within(dialog).getByLabelText("Price per request"), "0.007");
    await user.click(within(dialog).getByRole("button", { name: "Set price" }));

    await waitFor(() =>
      expect(writes.captured).toEqual([
        {
          url: expect.stringContaining("/api/admin/search-prices"),
          method: "POST",
          body: {
            backend: "linkup",
            per_request: "0.007",
            currency: null,
            tier: null,
            effective_from: null,
          },
        },
      ]),
    );
  });

  it("sends 0 as a price, since that is how out of band is said", async () => {
    const writes: Writes = { captured: [] };
    vi.stubGlobal("fetch", searchRoutes(undefined, { writes, searchPrices: [searchPrice()] }));
    const user = userEvent.setup();
    renderScreen(<AdminSearch />);

    const buttons = await screen.findAllByRole("button", { name: "Set price" });
    await user.click(buttons[1]!);
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(/0 means billed out of band/),
    ).toBeTruthy();
    await user.type(within(dialog).getByLabelText("Price per request"), "0");
    await user.type(within(dialog).getByLabelText("Tier (optional)"), "deep");
    await user.click(within(dialog).getByRole("button", { name: "Set price" }));

    await waitFor(() =>
      expect(writes.captured[0]?.body).toEqual({
        backend: "exa",
        per_request: "0",
        currency: null,
        tier: "deep",
        effective_from: null,
      }),
    );
  });
});
