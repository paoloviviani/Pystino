import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement } from "react";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AdminAlias, AdminModel, CatalogueDiscovery, Price } from "../lib/types";
import { jsonResponse } from "../test-helpers";
import { AdminModels } from "./AdminModels";

/**
 * The catalogue screen decides what users can spend money on, so the properties
 * worth pinning are the safety ones: an unpriced model is visibly flagged, a
 * model nobody can reach says so, drift in the dangerous direction is surfaced,
 * and nothing is imported without an explicit choice.
 */

function model(overrides: Partial<AdminModel> = {}): AdminModel {
  return {
    default_reasoning_effort: null,
    reasoning_efforts: null,
    provider_self_hosted: false,
    provider_syncs_metadata: false,
    id: "m1",
    name: "fast-summariser",
    upstream_model: "provider/fast-1",
    provider_id: "pr1",
    provider_name: "acme",
    provider_is_active: true,
    provider_out_of_credit_at: null,
    provider_kind: "provider",
    kind: "chat",
    display_name: null,
    description: null,
    is_active: true,
    is_public: false,
    context_window: 8192,
    max_output_tokens: null,
    max_input_tokens: null,
    created_at: "2026-08-01T10:00:00Z",
    current_price: {
      id: "p1",
      input_per_mtok: "1.000000000000",
      output_per_mtok: "2.000000000000",
      per_page: null,
      per_minute: null,
      per_mchar: null,
      per_extra_megapixel: null,
      per_search: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_image: null,
      per_image_by_size: null,
      currency: "EUR",
      effective_from: "2026-08-01T10:00:00Z",
      source: "manual",
    },
    input_modalities: ["text"],
    output_modalities: ["text"],
    supported_features: [],
    granted_to: ["research"],
    granted_to_users: [],
    aliases_pointing_here: [],
    ...overrides,
  };
}

const DISCOVERY: CatalogueDiscovery = {
  server: null,
  warnings: [],
  provider_url: "http://provider/v1/models",
  provider_model_count: 3,
  available: [
    {
      upstream_model: "provider/new-1",
      warnings: [],
      suggested_name: "new-1",
      input_per_mtok: "0.500000000000",
      output_per_mtok: "1.500000000000",
      per_page: null,
      per_minute: null,
      per_mchar: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_search: null,
      per_image: null,
      per_extra_megapixel: null,
      currency: "EUR",
      context_window: 32000,
      kind: "chat",
      input_modalities: ["text", "image"],
      output_modalities: ["text"],
      supported_features: ["tools"],
      blocked_reason: null,
      price_source: "provider",
      price_lists: [],
      max_input_tokens: null,
      max_output_tokens: null,
    },
    {
      upstream_model: "provider/dollar-1",
      warnings: [],
      suggested_name: "dollar-1",
      input_per_mtok: "0.900000000000",
      output_per_mtok: "1.900000000000",
      per_page: null,
      per_minute: null,
      per_mchar: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_search: null,
      per_image: null,
      per_extra_megapixel: null,
      currency: "USD",
      context_window: null,
      kind: "chat",
      input_modalities: [],
      output_modalities: [],
      supported_features: [],
      // ADR 0054: no longer blocked — the USD prices come along and the
      // conversion happens at admission.
      blocked_reason: null,
      price_source: "provider",
      price_lists: [],
      max_input_tokens: null,
      max_output_tokens: null,
    },
  ],
  catalogued: [],
  missing_upstream: [
    { id: "m-retired", name: "retired-model", upstream_model: "provider/retired", is_active: true },
  ],
  unparsable: [],
};

/** The same provider, asked with the community fill on.
 *
 * `provider/new-1` keeps the price the provider published — the fill must never
 * replace one — `provider/unpriced-1` gains one from the community file, and
 * `provider/nowhere-1` is listed by the provider and priced by nobody.
 */
const DISCOVERY_FILLED: CatalogueDiscovery = {
  ...DISCOVERY,
  available: [
    ...DISCOVERY.available,
    {
      upstream_model: "provider/unpriced-1",
      warnings: [],
      suggested_name: "unpriced-1",
      input_per_mtok: "0.250000000000",
      output_per_mtok: "0.750000000000",
      per_page: null,
      per_minute: null,
      per_mchar: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_search: null,
      per_image: null,
      per_extra_megapixel: null,
      currency: "USD",
      context_window: 8000,
      kind: "chat",
      input_modalities: [],
      output_modalities: [],
      supported_features: [],
      blocked_reason: null,
      price_source: "community",
      price_lists: [],
      max_input_tokens: null,
      max_output_tokens: null,
    },
    {
      upstream_model: "provider/nowhere-1",
      warnings: [],
      suggested_name: "nowhere-1",
      input_per_mtok: null,
      output_per_mtok: null,
      per_page: null,
      per_minute: null,
      per_mchar: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_search: null,
      per_image: null,
      per_extra_megapixel: null,
      currency: null,
      context_window: null,
      kind: "chat",
      input_modalities: [],
      output_modalities: [],
      supported_features: [],
      blocked_reason: "the provider publishes no price for this model",
      price_source: null,
      price_lists: [],
      max_input_tokens: null,
      max_output_tokens: null,
    },
  ],
};

/**
 * What the gateway does with `kind`, `status`, `local`, `provider_id`,
 * `catalogue`, `limit`/`offset` and the `counts` it adds. The rules themselves
 * are the gateway's (tests/test_model_list_filters.py); here "needs a price"
 * is the simple case of a model with no price at all.
 */
function serveModels(models: AdminModel[], query: URLSearchParams) {
  const status = (m: AdminModel) =>
    !m.is_active
      ? "inactive"
      : !m.provider_is_active
        ? "provider_off"
        : m.current_price === null
          ? "needs_price"
          : "active";
  const shown = (m: AdminModel) => m.kind !== ("search" as never) && m.provider_kind !== "internal";
  const wanted = (m: AdminModel) =>
    (!query.get("provider_id") || m.provider_id === query.get("provider_id")) &&
    (query.get("local") !== "true" || m.provider_self_hosted) &&
    (!query.get("catalogue") || shown(m));
  const base = models.filter(wanted);
  const counts: Record<string, { total: number; needs_price: number }> = {};
  for (const m of base.filter(shown)) {
    const entry = (counts[m.kind] ??= { total: 0, needs_price: 0 });
    entry.total += 1;
    if (status(m) === "needs_price") entry.needs_price += 1;
  }
  const chosen = base.filter(
    (m) =>
      (!query.get("kind") || m.kind === query.get("kind")) &&
      (!query.get("status") || status(m) === query.get("status")),
  );
  const limit = Number(query.get("limit") ?? 50);
  const offset = Number(query.get("offset") ?? 0);
  return {
    items: chosen.slice(offset, offset + limit),
    total: chosen.length,
    limit,
    offset,
    counts,
  };
}

function routes(
  models: AdminModel[],
  calls: {
    imported?: string[];
    /** Every `GET /api/admin/models` URL, for tests that assert on what was asked. */
    modelUrls?: string[];
    discoverUrls?: string[];
    importUrls?: string[];
    /** The import bodies as they were sent, for tests that assert the payload. */
    importBodies?: { models: { upstream_model: string; manual_price?: unknown }[] }[];
  } = {},
  captured: { bodies: unknown[] } = { bodies: [] },
  extra: { providers?: unknown[]; aliases?: unknown[] } = {},
) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    let payload: unknown = [];

    if (init?.body && method === "PATCH") {
      captured.bodies.push(JSON.parse(String(init.body)));
      return jsonResponse(models[0]);
    }

    // The alias list is a plain array, not a page, unlike every other listing.
    if (url.includes("/api/admin/aliases")) {
      return new Response(JSON.stringify(extra.aliases ?? []), {
        headers: { "content-type": "application/json" },
      });
    }

    if (url.includes("/api/admin/providers")) {
      payload = extra.providers ?? [
        {
          id: "pr1",
          name: "acme",
          description: null,
          base_url: "https://acme.test/v1",
          api_key_hint: "sk-a…3456",
          has_api_key: true,
          extra_headers: {},
          is_active: true,
          model_count: 1,
          created_at: "2026-08-01T10:00:00Z",
          updated_at: "2026-08-01T10:00:00Z",
        },
      ];
    } else if (url.includes("/models/discover")) {
      (calls.discoverUrls ??= []).push(url);
      payload = url.includes("fill_missing_prices=true") ? DISCOVERY_FILLED : DISCOVERY;
    } else if (url.includes("/models/import") && method === "POST") {
      (calls.importUrls ??= []).push(url);
      const body = JSON.parse(String(init?.body)) as {
        models: { upstream_model: string; manual_price?: unknown }[];
      };
      (calls.importBodies ??= []).push(body);
      calls.imported = body.models.map((entry) => entry.upstream_model);
      payload = {
        results: body.models.map((entry) => ({
          upstream_model: entry.upstream_model,
          name: "new-1",
          imported: true,
          priced: true,
          reason: null,
          // An entry that carried a price typed by hand is answered as one;
          // the older tests send no manual_price and are unaffected.
          price_source:
            entry.manual_price !== undefined
              ? "manual"
              : url.includes("fill_missing_prices=true")
                ? "community"
                : "provider",
        })),
      };
    } else if (url.includes("/api/admin/models")) {
      calls.modelUrls?.push(url);
      return jsonResponse(serveModels(models, new URL(url, "http://x").searchParams));
    }
    else if (url.includes("/api/admin/users")) payload = [];
    else if (url.includes("/api/admin/groups")) {
      payload = [
        { id: "g1", name: "research", description: null, source: "idp", is_active: true, member_count: 2, models: ["fast-summariser"] },
        { id: "g2", name: "teaching", description: null, source: "idp", is_active: true, member_count: 5, models: [] },
      ];
    }

    return jsonResponse(payload);
  });
}

/**
 * Where the router went, for the tests that assert on navigation.
 *
 * MemoryRouter keeps its location to itself and nothing on screen spells the
 * path out, so a component that reports it is the only way to tell "Edit opened
 * the model" from "Edit did nothing at all".
 */
const location = { pathname: "/", search: "" };

function Probe() {
  const current = useLocation();
  location.pathname = current.pathname;
  location.search = current.search;
  return null;
}

function renderScreen(element: ReactElement, entry = "/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  location.pathname = "/";
  location.search = "";
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        {element}
        <Probe />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => vi.unstubAllGlobals());

/** Pick the provider whose catalogue to inspect; nothing loads before that.
 *
 * Choosing the provider is the only step needed to see a catalogue. Whether to
 * fill missing prices from the community file is a checkbox on this same
 * screen, so there is no chooser to get past first (ADR 0053).
 */
async function openCatalogue(user: ReturnType<typeof userEvent.setup>) {
  const dialog = await screen.findByRole("dialog");
  await user.selectOptions(within(dialog).getByLabelText("Provider"), "pr1");
}

describe("AdminModels", () => {
  it("shows the display name a caller's picker will show, with the id beside it", async () => {
    vi.stubGlobal(
      "fetch",
      routes([model({ display_name: "Fast summariser" })]),
    );
    renderScreen(<AdminModels />);

    // The catalogue answers both questions: the display name is what people
    // read, the id is what a request has to carry — and a renamed model whose
    // id is invisible is how an operator ends up sending the wrong one.
    await waitFor(() => expect(screen.getByText("Fast summariser")).toBeInTheDocument());
    expect(screen.getByText("fast-summariser")).toBeInTheDocument();
  });

  it("shows no display-name line for a model that has none", async () => {
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
    // Nothing to show, so nothing shown — not the id repeated as its own name.
    expect(screen.queryByText("Unnamed")).not.toBeInTheDocument();
  });

  it("groups the catalogue by what each model is for, one tab per kind", async () => {
    // A chat model, an embedding model and an OCR model are not alternatives
    // an operator picks between — they are different things in one table, and
    // the columns that matter differ between them.
    vi.stubGlobal(
      "fetch",
      routes([
        model(),
        model({ id: "m2", name: "vectoriser", kind: "embedding" }),
        model({ id: "m3", name: "reader", kind: "ocr" }),
      ]),
    );
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
    const tabs = within(screen.getByRole("tablist"));
    expect(tabs.getByRole("tab", { name: /^Chat/ })).toBeInTheDocument();
    expect(tabs.getByRole("tab", { name: /^Embeddings/ })).toBeInTheDocument();
    expect(tabs.getByRole("tab", { name: /^OCR/ })).toBeInTheDocument();
    // Nothing of that kind, so no empty tab: "no image models" is not
    // information anybody needs on this screen.
    expect(tabs.queryByRole("tab", { name: /^Images/ })).not.toBeInTheDocument();
    // One kind at a time: the embedding model is not on the chat tab.
    expect(screen.queryByText("vectoriser")).not.toBeInTheDocument();
  });

  it.each([
    ["transcription", "Transcription", /\/v1\/audio\/transcriptions/],
    ["rerank", "Rerank", /^\/v1\/rerank$/],
    ["decision", "Decisions", /\/v1\/decisions · \/v1\/systemone/],
  ] as const)(
    "gives %s models their own tab, with the route that serves them beside the title",
    async (kind, tab, endpoint) => {
      vi.stubGlobal("fetch", routes([model(), model({ id: "m5", name: "other-one", kind })]));
      renderScreen(<AdminModels />);

      await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
      await userEvent.click(screen.getByRole("tab", { name: new RegExp(`^${tab}`) }));
      expect(screen.getByText("other-one")).toBeInTheDocument();
      expect(screen.getByRole("heading", { name: tab })).toBeInTheDocument();
      expect(screen.getByText(endpoint)).toBeInTheDocument();
    },
  );

  it("counts each tab, so a long catalogue is legible at a glance", async () => {
    vi.stubGlobal(
      "fetch",
      routes([
        model(),
        model({ id: "m2", name: "second-chat" }),
        model({ id: "m3", name: "vectoriser", kind: "embedding" }),
      ]),
    );
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("second-chat")).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: /^Chat/ })).toHaveTextContent("2");
    expect(screen.getByRole("tab", { name: /^Embeddings/ })).toHaveTextContent("1");
  });

  it("shows a kind the console has never heard of rather than hiding it", async () => {
    // The gateway's enum can gain a value before this file does, and a model
    // that exists but renders nowhere is worse than one under a raw heading.
    vi.stubGlobal(
      "fetch",
      routes([model({ id: "m9", name: "future-thing", kind: "hologram" as never })]),
    );
    renderScreen(<AdminModels />);

    // Its own tab, under the name the server gave it, and selected because
    // it is the only one there is.
    await waitFor(() => expect(screen.getByText("future-thing")).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: /^hologram/ })).toHaveAttribute("aria-selected", "true");
  });

  it("does not render the deployment's own infrastructure as a catalogue row", async () => {
    // The extractor's `markitdown` row is seeded by default (migration 0041)
    // and exists so grants, prices and the ledger have something to hang on;
    // rendering it beside the catalogue presents plumbing as a choice, with a
    // "no price" warning that is the design and not an oversight. The admin
    // API still returns the row, and marks it `provider_kind: "internal"` —
    // hidden here is presentation, exactly as the search tiers above.
    vi.stubGlobal(
      "fetch",
      routes([
        model(),
        model({
          id: "m7",
          name: "markitdown",
          upstream_model: "markitdown",
          provider_name: "extractor",
          provider_kind: "internal",
          kind: "ocr",
          current_price: null,
          granted_to: [],
        }),
      ]),
    );
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
    expect(screen.queryByText("markitdown")).not.toBeInTheDocument();
  });

  it("lists a model with its current price", async () => {
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
    expect(screen.getByText("€1.00")).toBeInTheDocument();
    expect(screen.getByText("€2.00")).toBeInTheDocument();
  });

  it("flags an unpriced model", async () => {
    // An unpriced model serves happily and records a cost of zero, which is a
    // quiet way to give money away. It must be visible in the list.
    vi.stubGlobal("fetch", routes([model({ current_price: null })]));
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("No price")).toBeInTheDocument());
    // …and the one status says so, rather than a model that looks fine.
    // (Twice in the DOM: a phone shows the pill under the name instead of its column.)
    expect(within(screen.getByRole("table")).getAllByText("Needs a price").length).toBeGreaterThan(0);
  });

  it("shows what a model can do", async () => {
    vi.stubGlobal(
      "fetch",
      routes([
        model({
          input_modalities: ["image", "text"],
          supported_features: ["json_mode", "tools"],
        }),
      ]),
    );
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
    // Scoped to the listing: the Add dialog is mounted from the start, closed,
    // and its capability boxes are called "image" and "text" too.
    const listing = within(screen.getByRole("table"));
    // Icons with the words as their label and tooltip. "text" is not shown:
    // every model takes text, so an icon for it is noise that crowds out the
    // ones that distinguish models from each other.
    expect(listing.getByRole("img", { name: "Reads images" })).toBeInTheDocument();
    expect(listing.getByRole("img", { name: "Tools" })).toBeInTheDocument();
    expect(listing.getByRole("img", { name: "JSON mode" })).toBeInTheDocument();
    expect(listing.queryByRole("img", { name: /text/i })).not.toBeInTheDocument();
  });

  it("says nothing was stated rather than implying a model cannot", async () => {
    // Most catalogued models predate capabilities. Rendering that as crosses
    // would turn an absence of information into a claim.
    vi.stubGlobal("fetch", routes([model({ input_modalities: [], supported_features: [] })]));
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("not stated")).toBeInTheDocument());
  });

  it("links each model to its own page, by name and by button", async () => {
    // Both, deliberately. The name is what someone points at and is a real
    // anchor, so "open in a new tab" works; the button is what the eye finds in
    // a row of actions. Everything that configures a model — capabilities,
    // price, access — is behind it.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    const link = await screen.findByRole("link", { name: "fast-summariser" });
    expect(link).toHaveAttribute("href", "/admin/models/m1");

    await user.click(screen.getByRole("button", { name: "Edit" }));
    expect(location.pathname).toBe("/admin/models/m1");
  });

  it("says when a model is granted to nobody", async () => {
    vi.stubGlobal("fetch", routes([model({ granted_to: [] })]));
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("Nobody")).toBeInTheDocument());
  });

  it("does not ask the provider until asked", async () => {
    // Discovery calls out over the network. A page that hangs on load because a
    // third party is slow is worse than one with a button on it.
    const fetchMock = routes([model()]);
    vi.stubGlobal("fetch", fetchMock);
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
    expect(fetchMock.mock.calls.map(String).some((url) => url.includes("discover"))).toBe(false);
  });

  it("does not fetch a catalogue until a provider is chosen", async () => {
    // "What is on offer" is only meaningful about one endpoint (ADR 0027).
    const user = userEvent.setup();
    const fetchMock = routes([model()]);
    vi.stubGlobal("fetch", fetchMock);
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await screen.findByRole("dialog");
    expect(fetchMock.mock.calls.map(String).some((url) => url.includes("discover"))).toBe(false);
  });

  it("asks the provider alone until the community fill is ticked", async () => {
    // The flow's shape, asserted: choosing a provider is enough to see a
    // catalogue, and the fill is a refinement of that answer rather than a
    // question standing in front of it. It was a modal asked before the
    // provider was known, where picking wrong returned an empty screen.
    const user = userEvent.setup();
    const calls: { discoverUrls?: string[] } = {};
    vi.stubGlobal("fetch", routes([model()], calls));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await waitFor(() => expect(screen.getByText("new-1")).toBeInTheDocument());

    expect(calls.discoverUrls?.[0]).toContain("fill_missing_prices=false");
    expect(screen.queryByText("community")).not.toBeInTheDocument();

    await user.click(screen.getByRole("checkbox", { name: /fill missing prices/i }));
    await waitFor(() => expect(screen.getByText("unpriced-1")).toBeInTheDocument());
    expect(calls.discoverUrls?.some((url) => url.includes("fill_missing_prices=true"))).toBe(true);
  });

  it("says which prices a third party supplied, and which the provider did", async () => {
    // The point of the tick is that some of these figures come from a community
    // file. A screen that mixes them without saying so invites an operator to
    // read all of them as the counterparty's own.
    const user = userEvent.setup();
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await user.click(screen.getByRole("checkbox", { name: /fill missing prices/i }));

    await waitFor(() => expect(screen.getByText("unpriced-1")).toBeInTheDocument());
    // Exactly one row is marked: the filled one. The provider's own prices are
    // unmarked, which is what makes the mark mean something.
    expect(screen.getAllByText("community")).toHaveLength(1);
    // And a model nobody prices can now be selected: a price entered on the
    // row itself is what makes it importable, which is the whole point of the
    // fields this dialog offers (this used to pin the opposite).
    expect(screen.getByRole("checkbox", { name: /Import nowhere-1/i })).toBeEnabled();
  });

  it("imports with the same fill the prices were reviewed under", async () => {
    // Otherwise the figures written to the append-only history are not the
    // figures anyone approved.
    const user = userEvent.setup();
    const calls: { imported?: string[]; importUrls?: string[] } = {};
    vi.stubGlobal("fetch", routes([model()], calls));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await user.click(screen.getByRole("checkbox", { name: /fill missing prices/i }));
    await waitFor(() => expect(screen.getByText("unpriced-1")).toBeInTheDocument());

    await user.click(screen.getByRole("checkbox", { name: "Import unpriced-1" }));
    await user.click(screen.getByRole("button", { name: /^Import/ }));

    await waitFor(() => expect(calls.imported).toEqual(["provider/unpriced-1"]));
    expect(calls.importUrls?.[0]).toContain("fill_missing_prices=true");
    expect(await screen.findByText(/with a public list price/i)).toBeInTheDocument();
  });

  it("sends the chosen public source to the preview and to the import", async () => {
    const user = userEvent.setup();
    const calls: { discoverUrls?: string[]; importUrls?: string[] } = {};
    vi.stubGlobal("fetch", routes([model()], calls));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    const source = await screen.findByRole("combobox", { name: "Public source" });
    expect(source).toBeDisabled();
    await user.click(screen.getByRole("checkbox", { name: /from public sources/i }));
    await waitFor(() => expect(screen.getByText("unpriced-1")).toBeInTheDocument());
    expect(calls.discoverUrls?.at(-1)).toContain("public_source=both");

    await user.selectOptions(source, "models.dev");
    await waitFor(() => expect(calls.discoverUrls?.at(-1)).toContain("public_source=models_dev"));
    await waitFor(() => expect(screen.getByText("unpriced-1")).toBeInTheDocument());
    await user.click(screen.getByRole("checkbox", { name: "Import unpriced-1" }));
    await user.click(screen.getByRole("button", { name: /^Import/ }));

    await waitFor(() => expect(calls.importUrls?.[0]).toContain("public_source=models_dev"));
  });

  it("surfaces models we still serve that the provider has dropped", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);

    await waitFor(() =>
      expect(screen.getByText(/no longer offered upstream/i)).toBeInTheDocument(),
    );
    // Both halves, in the direction that says which is which. "retired-model
    // (provider/retired)" reads as one model with two names; the point is that
    // ours asks for an id the provider does not have.
    const ours = screen.getByRole("link", { name: "retired-model" });
    // And it links to the model, which is where it gets repointed or retired.
    expect(ours).toHaveAttribute("href", "/admin/models/m-retired");
    expect(ours.parentElement).toHaveTextContent("provider/retired");
    // The direction is carried by the arrow, so the row itself stays one line.
    expect(ours.parentElement).toHaveTextContent("→");
  });

  it("shows why prices are missing, and which lists priced a row", async () => {
    const user = userEvent.setup();
    const [first, ...rest] = DISCOVERY.available;
    const discovery: CatalogueDiscovery = {
      ...DISCOVERY,
      warnings: ["Prices from models.dev could not be read."],
      available: [
        { ...first!, price_source: "community", price_lists: ["litellm", "models_dev"] },
        ...rest,
      ],
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/admin/providers"))
          return jsonResponse([
            {
              id: "pr1",
              name: "cloud",
              description: null,
              base_url: "https://cloud.example/v1",
              api_key_hint: "",
              has_api_key: true,
              extra_headers: {},
              is_active: true,
              model_count: 1,
              created_at: "2026-08-01T10:00:00Z",
              updated_at: "2026-08-01T10:00:00Z",
            },
          ]);
        if (url.includes("/models/discover")) return jsonResponse(discovery);
        if (url.includes("/api/admin/models")) return jsonResponse([model()]);
        return jsonResponse([]);
      }),
    );
    renderScreen(<AdminModels />);
    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);

    expect(
      await screen.findByText("Prices from models.dev could not be read."),
    ).toBeInTheDocument();
    expect(screen.getByText("Check before importing")).toBeInTheDocument();
    expect(screen.getByText("LiteLLM · models.dev")).toBeInTheDocument();
  });

  it("shows the server probe's warning on a discovered model and the server itself", async () => {
    const user = userEvent.setup();
    const [first, ...rest] = DISCOVERY.available;
    const discovery: CatalogueDiscovery = {
      ...DISCOVERY,
      server: "vLLM 0.10.1",
      warnings: [],
      available: [
        { ...first!, warnings: ["The model wrote a tool call as plain text."] },
        ...rest,
      ],
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/admin/providers"))
          return jsonResponse([
            {
              id: "pr1",
              name: "gpu",
              description: null,
              base_url: "http://gpu:8000/v1",
              api_key_hint: "",
              has_api_key: false,
              extra_headers: {},
              is_active: true,
              model_count: 1,
              created_at: "2026-08-01T10:00:00Z",
              updated_at: "2026-08-01T10:00:00Z",
            },
          ]);
        if (url.includes("/models/discover")) return jsonResponse(discovery);
        if (url.includes("/api/admin/models")) return jsonResponse([model()]);
        return jsonResponse([]);
      }),
    );
    renderScreen(<AdminModels />);
    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);

    expect(await screen.findByText("Server: vLLM 0.10.1")).toBeInTheDocument();
    expect(
      screen.getByText("The model wrote a tool call as plain text."),
    ).toBeInTheDocument();
  });

  it("says when a dropped model is already deactivated", async () => {
    // The urgency differs: a deactivated model cannot be called, so this is a
    // tidy-up rather than a request waiting to fail.
    const user = userEvent.setup();
    const discovery: CatalogueDiscovery = {
      ...DISCOVERY,
      missing_upstream: [
        { id: "m-off", name: "old-model", upstream_model: "provider/gone", is_active: false },
      ],
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/admin/providers"))
          return jsonResponse([
            {
              id: "pr1",
              name: "acme",
              description: null,
              base_url: "https://acme.test/v1",
              api_key_hint: "sk-a…3456",
              has_api_key: true,
              extra_headers: {},
              is_active: true,
              model_count: 1,
              created_at: "2026-08-01T10:00:00Z",
              updated_at: "2026-08-01T10:00:00Z",
            },
          ]);
        if (url.includes("/models/discover")) return jsonResponse(discovery);
        if (url.includes("/api/admin/models")) return jsonResponse([model()]);
        return jsonResponse([]);
      }),
    );
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);

    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Inactive")).toBeInTheDocument();
  });

  it("does not flag a served model of another category as withdrawn", async () => {
    // The gateway lists the whole catalogue now, so a model it reports
    // `catalogued` (an embedding model, say) must never show as withdrawn.
    const user = userEvent.setup();
    const discoveryAcrossCategories: CatalogueDiscovery = {
      ...DISCOVERY,
      catalogued: [
        {
          id: "m-embed",
          name: "our-embedder",
          upstream_model: "provider/embed-1",
          is_active: true,
        },
      ],
      missing_upstream: [],
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/models/discover")) return jsonResponse(discoveryAcrossCategories);
        if (url.includes("/api/admin/providers"))
          return jsonResponse([
            {
              id: "pr1",
              name: "acme",
              description: null,
              base_url: "https://acme.test/v1",
              api_key_hint: "sk-a…3456",
              has_api_key: true,
              extra_headers: {},
              is_active: true,
              model_count: 1,
              created_at: "2026-08-01T10:00:00Z",
              updated_at: "2026-08-01T10:00:00Z",
            },
          ]);
        if (url.includes("/api/admin/models")) return jsonResponse([model()]);
        return jsonResponse([]);
      }),
    );
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);

    await waitFor(() => expect(screen.getByText("new-1")).toBeInTheDocument());
    expect(screen.queryByText(/no longer offered upstream/i)).not.toBeInTheDocument();
  });

  it("imports a model priced in another currency", async () => {
    // ADR 0054: USD prices come along as published, and conversion happens
    // at admission using the day's rate.
    const user = userEvent.setup();
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    const checkbox = await screen.findByLabelText("Import dollar-1");
    expect(checkbox).toBeEnabled();
    expect(screen.queryByText(/cannot import/i)).not.toBeInTheDocument();
  });

  it("imports only what was explicitly selected", async () => {
    // Auto-adopting whatever a provider publishes would let their release notes
    // change what users can spend money on.
    const user = userEvent.setup();
    const calls: { imported?: string[] } = {};
    vi.stubGlobal("fetch", routes([model()], calls));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    const dialog = await screen.findByRole("dialog");

    const importButton = within(dialog).getByRole("button", { name: /^Import/ });
    expect(importButton).toBeDisabled();

    await user.click(await screen.findByLabelText("Import new-1"));
    await user.click(within(dialog).getByRole("button", { name: /^Import/ }));

    await waitFor(() => expect(calls.imported).toEqual(["provider/new-1"]));
  });

  it("sends the chosen provider with the import", async () => {
    const user = userEvent.setup();
    const seen: string[] = [];
    const base = routes([model()]);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        seen.push(String(input));
        return base(input, init);
      }),
    );
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await user.click(await screen.findByLabelText("Import new-1"));
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: /^Import/ }),
    );

    await waitFor(() =>
      expect(seen.some((url) => url.includes("/models/import?provider_id=pr1"))).toBe(true),
    );
  });

  it("offers no catalogue tag control: discovery always covers the whole catalogue", async () => {
    const user = userEvent.setup();
    const calls: { discoverUrls?: string[]; importUrls?: string[] } = {};
    vi.stubGlobal("fetch", routes([model()], calls));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await user.click(await screen.findByLabelText("Import new-1"));

    expect(screen.queryByLabelText("Catalogue tag")).not.toBeInTheDocument();
    expect(screen.queryByText(/filters its catalogue by tag/i)).not.toBeInTheDocument();
    expect(calls.discoverUrls?.every((url) => !url.includes("tag="))).toBe(true);

    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: /^Import/ }),
    );
    await waitFor(() => expect(calls.importUrls?.length).toBe(1));
    expect(calls.importUrls?.[0]).not.toContain("tag=");
  });

  it("asks for the provider before anything else when adding a model by hand", async () => {    // Position, not existence: a model is routed through one endpoint
    // (ADR 0027), so the provider is the decision the rest of the form hangs
    // on. It sat below fields its answer constrains, and read as an
    // afterthought — the order here is what keeps it first.
    const user = userEvent.setup();
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Add model manually" }));
    const dialog = await screen.findByRole("dialog");

    const provider = within(dialog).getByLabelText("Provider");
    const name = within(dialog).getByLabelText("Name");
    const upstream = within(dialog).getByLabelText("Upstream model");
    expect(provider.compareDocumentPosition(name) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(
      provider.compareDocumentPosition(upstream) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("pre-ticks Images in tool results when a hand-made model accepts images", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Add model manually" }));
    const dialog = await screen.findByRole("dialog");
    const features = within(within(dialog).getByRole("group", { name: "Features" }));
    const option = () => features.getByRole("checkbox", { name: /^Images in tool results/ });

    // Only meaningful with image input, so it waits for it.
    expect(option()).toBeDisabled();
    expect(option()).not.toBeChecked();

    const accepts = within(within(dialog).getByRole("group", { name: "Accepts" }));
    await user.click(accepts.getByRole("checkbox", { name: /^image/ }));
    expect(option()).toBeEnabled();
    expect(option()).toBeChecked();
  });

  it("leaves the deployment's own plumbing out of the provider pickers", async () => {
    // The extractor's row is infrastructure with a fixed builtin catalogue —
    // the model list already hides its rows, and offering it in the pickers
    // would re-present the same plumbing as a choice one screen later. Search
    // backends stay out for the older reason (ADR 0071: they have their own
    // screen); both pickers share the verdict.
    const user = userEvent.setup();
    const base = routes([model()]);
    const row = (id: string, name: string, kind: string) => ({
      id,
      name,
      description: null,
      base_url: `https://${id}.test/v1`,
      api_key_hint: null,
      has_api_key: false,
      extra_headers: {},
      is_active: true,
      kind,
      model_count: 1,
      created_at: "2026-08-01T10:00:00Z",
      updated_at: "2026-08-01T10:00:00Z",
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).includes("/api/admin/providers")) {
          return jsonResponse([
            row("pr1", "acme", "provider"),
            row("prx", "extractor", "internal"),
            row("prs", "exa", "search"),
          ]);
        }
        return base(input, init);
      }),
    );
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Add model manually" }));
    const createDialog = await screen.findByRole("dialog");
    expect(
      within(within(createDialog).getByLabelText("Provider"))
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["Choose an endpoint…", "acme (https://pr1.test/v1)"]);
    await user.click(within(createDialog).getByRole("button", { name: "Cancel" }));

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    const discoveryDialog = await screen.findByRole("dialog");
    expect(
      within(within(discoveryDialog).getByLabelText("Provider"))
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["Choose an endpoint…", "acme"]);
  });

  it("offers a price on a ticked unpriced row, and imports it by hand", async () => {
    // The provider lists the model and prices nothing; until now the only way
    // in was one form per model. The price is typed on the row itself, sent
    // with the import, and the answer says who supplied it.
    const user = userEvent.setup();
    const calls: {
      imported?: string[];
      importUrls?: string[];
      importBodies?: { models: { upstream_model: string; manual_price?: unknown }[] }[];
    } = {};
    vi.stubGlobal("fetch", routes([model()], calls));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await user.click(screen.getByRole("checkbox", { name: /fill missing prices/i }));
    await waitFor(() => expect(screen.getByText("nowhere-1")).toBeInTheDocument());

    // Nothing to type until the row is chosen: the fields belong to a row, not
    // to the dialog.
    expect(screen.queryByLabelText("Input, per million tokens")).not.toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "Import nowhere-1" }));
    await user.type(await screen.findByLabelText("Input, per million tokens"), "1.5");
    await user.type(screen.getByLabelText("Output, per million tokens"), "6");

    await user.click(screen.getByRole("button", { name: /^Import/ }));
    await waitFor(() => expect(calls.imported).toEqual(["provider/nowhere-1"]));
    expect(calls.importBodies).toHaveLength(1);
    expect(calls.importBodies?.[0]?.models[0]?.manual_price).toEqual({
      input_per_mtok: "1.5",
      output_per_mtok: "6",
    });
    expect(await screen.findByText(/with the price entered by hand/i)).toBeInTheDocument();
  });

  it("does not import an unpriced row whose price is missing or malformed", async () => {
    // An empty price would import the model unpriced, which is the refusal the
    // server keeps; a malformed one would be refused there anyway. Both are
    // stopped at the button, with the reason under the field.
    const user = userEvent.setup();
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await user.click(screen.getByRole("checkbox", { name: /fill missing prices/i }));
    await waitFor(() => expect(screen.getByText("nowhere-1")).toBeInTheDocument());
    await user.click(screen.getByRole("checkbox", { name: "Import nowhere-1" }));

    const importButton = await screen.findByRole("button", { name: /^Import/ });
    await waitFor(() => expect(importButton).toBeDisabled());

    const input = screen.getByLabelText("Input, per million tokens");
    await user.type(input, "1,5");
    expect(importButton).toBeDisabled();
    expect(screen.getByText(/digits and an optional decimal point/i)).toBeInTheDocument();

    await user.clear(input);
    await user.type(input, "1.5");
    await user.type(screen.getByLabelText("Output, per million tokens"), "6");
    await waitFor(() => expect(importButton).toBeEnabled());
  });

  it("asks the currency only when one is typed, and then only three letters", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await user.click(screen.getByRole("checkbox", { name: /fill missing prices/i }));
    await waitFor(() => expect(screen.getByText("nowhere-1")).toBeInTheDocument());
    await user.click(screen.getByRole("checkbox", { name: "Import nowhere-1" }));

    const importButton = await screen.findByRole("button", { name: /^Import/ });
    const currency = screen.getByLabelText("Currency");
    // Empty means the gateway's billing currency — the same default the model
    // page's price form sends — so an empty field is a valid one.
    expect(currency).toHaveValue("");
    await user.type(currency, "EURO");
    await user.type(screen.getByLabelText("Input, per million tokens"), "1");
    await user.type(screen.getByLabelText("Output, per million tokens"), "2");
    await waitFor(() => expect(importButton).toBeDisabled());

    await user.clear(currency);
    await user.type(currency, "EUR");
    await waitFor(() => expect(importButton).toBeEnabled());
  });

  it("asks each kind for the rates it is metered on", async () => {
    // A chat model bills output tokens too, an embedding model generates none,
    // an OCR model charges by the page, and a search tier is metered per
    // request — the same rule the server enforces, mirrored so the row says
    // what it needs before the import is refused for saying something else.
    const user = userEvent.setup();
    const base = routes([model()]);
    const unpriced = (upstream: string, kind: string) => ({
      upstream_model: upstream,
      suggested_name: upstream.replace("provider/", ""),
      input_per_mtok: null,
      output_per_mtok: null,
      per_page: null,
      per_minute: null,
      per_mchar: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_search: null,
      per_image: null,
      per_extra_megapixel: null,
      currency: null,
      context_window: null,
      kind,
      input_modalities: [],
      output_modalities: [],
      supported_features: [],
      blocked_reason: "the provider publishes no price: enter one to import it",
      price_source: null,
      max_input_tokens: null,
      max_output_tokens: null,
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).includes("/models/discover")) {
          return jsonResponse({
            ...DISCOVERY_FILLED,
            available: [
              unpriced("provider/plain-chat", "chat"),
              unpriced("provider/the-embedder", "embedding"),
              unpriced("provider/the-reader", "ocr"),
              unpriced("provider/the-finder", "search"),
            ],
          });
        }
        return base(input, init);
      }),
    );
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await waitFor(() => expect(screen.getByText("plain-chat")).toBeInTheDocument());

    for (const name of ["plain-chat", "the-embedder", "the-reader", "the-finder"]) {
      await user.click(screen.getByRole("checkbox", { name: `Import ${name}` }));
    }

    // The chat row wants both token rates; the embedding row only an input
    // rate; the OCR row only a page rate.
    expect(screen.getAllByLabelText("Input, per million tokens")).toHaveLength(2);
    expect(screen.getByLabelText("Output, per million tokens")).toBeInTheDocument();
    expect(screen.getByLabelText("Per page")).toBeInTheDocument();
    // And the search tier wants nothing at all — it was never priced per token.
    expect(screen.getAllByLabelText("Currency")).toHaveLength(3);
    const searchTable = screen.getByRole("list", { name: /search models/i });
    expect(within(searchTable).queryAllByRole("textbox")).toHaveLength(0);
  });

  it("copies the typed price to every other ticked unpriced row", async () => {
    // A provider with many models at one rate would otherwise mean retyping
    // the same three figures per row.
    const user = userEvent.setup();
    const calls: {
      importBodies?: { models: { upstream_model: string; manual_price?: unknown }[] }[];
    } = {};
    const base = routes([model()], calls);
    const unpriced = (upstream: string) => ({
      upstream_model: upstream,
      suggested_name: upstream.replace("provider/", ""),
      input_per_mtok: null,
      output_per_mtok: null,
      per_page: null,
      per_minute: null,
      per_mchar: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_search: null,
      per_image: null,
      per_extra_megapixel: null,
      currency: null,
      context_window: null,
      kind: "chat",
      input_modalities: [],
      output_modalities: [],
      supported_features: [],
      blocked_reason: "the provider publishes no price: enter one to import it",
      price_source: null,
      max_input_tokens: null,
      max_output_tokens: null,
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).includes("/models/discover")) {
          return jsonResponse({
            ...DISCOVERY_FILLED,
            available: [unpriced("provider/cheap-a"), unpriced("provider/cheap-b")],
          });
        }
        return base(input, init);
      }),
    );
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await waitFor(() => expect(screen.getByText("cheap-a")).toBeInTheDocument());
    await user.click(screen.getByRole("checkbox", { name: "Import cheap-a" }));
    await user.click(screen.getByRole("checkbox", { name: "Import cheap-b" }));

    const firstInput = (await screen.findAllByLabelText("Input, per million tokens"))[0]!;
    await user.type(firstInput, "0.5");
    await user.type(screen.getAllByLabelText("Output, per million tokens")[0]!, "2");
    await user.click(
      await screen.findByRole("button", { name: /apply this price to all ticked/i }),
    );

    // Both rows carry the same figures now, and both go out priced by hand.
    const inputs = screen.getAllByLabelText("Input, per million tokens");
    expect(inputs).toHaveLength(2);
    expect(inputs[1]).toHaveValue("0.5");
    expect(screen.getAllByLabelText("Output, per million tokens")[1]).toHaveValue("2");

    await user.click(screen.getByRole("button", { name: /^Import/ }));
    await waitFor(() => expect(calls.importBodies).toHaveLength(1));
    expect(calls.importBodies?.[0]?.models).toEqual([
      {
        upstream_model: "provider/cheap-a",
        manual_price: { input_per_mtok: "0.5", output_per_mtok: "2" },
      },
      {
        upstream_model: "provider/cheap-b",
        manual_price: { input_per_mtok: "0.5", output_per_mtok: "2" },
      },
    ]);
  });

  it("asks for a price when the chosen kind cannot be billed by the provider's", async () => {
    // Token rates on a model set to transcription would record every request
    // at zero.
    const user = userEvent.setup();
    const calls: {
      importBodies?: { models: { upstream_model: string; manual_price?: unknown }[] }[];
    } = {};
    const base = routes([model()], calls);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).includes("/models/discover")) {
          return jsonResponse({
            ...DISCOVERY_FILLED,
            available: [
              {
                ...DISCOVERY_FILLED.available[0],
                upstream_model: "provider/voxtral",
                suggested_name: "voxtral",
                kind: "chat",
                price_source: "provider",
                input_per_mtok: "0.11",
                output_per_mtok: "0.33",
                per_minute: null,
                currency: "USD",
                blocked_reason: null,
              },
            ],
          });
        }
        return base(input, init);
      }),
    );
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await waitFor(() => expect(screen.getByText("voxtral")).toBeInTheDocument());
    await user.click(screen.getByRole("checkbox", { name: "Import voxtral" }));
    expect(screen.getByText(/0\.11/)).toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText("Kind"), "transcription");
    expect(screen.queryByText(/0\.11/)).not.toBeInTheDocument();
    expect(screen.getByText(/The provider's price is for a .* model\./)).toBeInTheDocument();
    expect(screen.queryByText("Is this a server you run yourself?")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Import \d/ })).toBeDisabled();

    await user.selectOptions(screen.getByLabelText("Kind"), "chat");
    expect(screen.getByText(/0\.11/)).toBeInTheDocument();
    expect(screen.queryByLabelText("Per minute of audio")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Import \d/ })).toBeEnabled();

    await user.selectOptions(screen.getByLabelText("Kind"), "transcription");
    await user.type(screen.getByLabelText("Per minute of audio"), "0.004");
    await user.click(screen.getByRole("button", { name: /^Import \d/ }));
    await waitFor(() => expect(calls.importBodies).toHaveLength(1));
    expect(calls.importBodies?.[0]?.models).toEqual([
      {
        upstream_model: "provider/voxtral",
        manual_price: { per_minute: "0.004" },
        kind: "transcription",
      },
    ]);
  });

  it("claims no missing price when a free self-hosted row's kind is changed", async () => {
    const user = userEvent.setup();
    const base = routes([model()], {}, { bodies: [] }, {
      providers: [{ id: "pr1", name: "local", plugin: "vllm", is_active: true }],
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes("/provider-plugins")) {
          // A plain array on the wire, not a page like the other listings.
          return new Response(JSON.stringify([{ name: "vllm", self_hosted: true }]));
        }
        if (url.includes("/models/discover")) {
          return jsonResponse({
            ...DISCOVERY_FILLED,
            available: [
              {
                ...DISCOVERY_FILLED.available[0],
                upstream_model: "local/voice",
                suggested_name: "voice",
                price_source: "self_hosted_default",
                input_per_mtok: "0",
                output_per_mtok: "0",
                per_minute: "0",
                per_page: "0",
                per_mchar: null,
                currency: "EUR",
              },
            ],
          });
        }
        return base(input, init);
      }),
    );
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await waitFor(() => expect(screen.getByText("voice")).toBeInTheDocument());
    await user.click(screen.getByRole("checkbox", { name: "Import voice" }));

    for (const kind of ["speech", "transcription", "ocr"]) {
      await user.selectOptions(screen.getByLabelText("Kind"), kind);
      expect(screen.queryByText("No price yet"), kind).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: /^Import \d/ })).toBeEnabled();
    }
  });

  it("lets the kind of a ticked row be set, and prices it in that kind's unit", async () => {
    // Discovery listed a speech model as chat. The row asked for token prices,
    // the wrong unit for it. Setting its kind changes the rates asked for and
    // goes out with the import, so it is not left to be fixed afterwards.
    const user = userEvent.setup();
    const calls: {
      importBodies?: { models: { upstream_model: string; manual_price?: unknown }[] }[];
    } = {};
    const base = routes([model()], calls);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).includes("/models/discover")) {
          return jsonResponse({
            ...DISCOVERY_FILLED,
            available: [
              {
                upstream_model: "provider/speech-a",
                suggested_name: "speech-a",
                input_per_mtok: null,
                output_per_mtok: null,
                per_page: null,
                per_minute: null,
                per_mchar: null,
                cache_read_per_mtok: null,
                cache_write_per_mtok: null,
                per_search: null,
                per_image: null,
                per_extra_megapixel: null,
                currency: null,
                context_window: null,
                kind: "chat",
                input_modalities: [],
                output_modalities: [],
                supported_features: [],
                blocked_reason: "the provider publishes no price: enter one to import it",
                price_source: null,
                max_input_tokens: null,
                max_output_tokens: null,
              },
            ],
          });
        }
        return base(input, init);
      }),
    );
    renderScreen(<AdminModels />);

    await user.click(screen.getByRole("button", { name: "Discover from providers" }));
    await openCatalogue(user);
    await waitFor(() => expect(screen.getByText("speech-a")).toBeInTheDocument());
    await user.click(screen.getByRole("checkbox", { name: "Import speech-a" }));

    expect(screen.getByLabelText("Input, per million tokens")).toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText("Kind"), "transcription");
    expect(screen.queryByLabelText("Input, per million tokens")).not.toBeInTheDocument();
    await user.type(screen.getByLabelText("Per minute of audio"), "0.006");

    await user.click(screen.getByRole("button", { name: /^Import/ }));
    await waitFor(() => expect(calls.importBodies).toHaveLength(1));
    expect(calls.importBodies?.[0]?.models).toEqual([
      {
        upstream_model: "provider/speech-a",
        manual_price: { per_minute: "0.006" },
        kind: "transcription",
      },
    ]);
  });

  describe("cache rates on a hand-typed price", () => {
    const unpriced = (upstream: string, kind = "chat") => ({
      upstream_model: upstream,
      suggested_name: upstream.replace("provider/", ""),
      input_per_mtok: null,
      output_per_mtok: null,
      per_page: null,
      per_minute: null,
      per_mchar: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_search: null,
      per_image: null,
      per_extra_megapixel: null,
      currency: null,
      context_window: null,
      kind,
      input_modalities: [],
      output_modalities: [],
      supported_features: [],
      blocked_reason: "the provider publishes no price: enter one to import it",
      price_source: null,
      max_input_tokens: null,
      max_output_tokens: null,
    });
    const setup = async (rows: ReturnType<typeof unpriced>[]) => {
      const user = userEvent.setup();
      const calls: {
        importBodies?: { models: { upstream_model: string; manual_price?: unknown }[] }[];
      } = {};
      const base = routes([model()], calls);
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          if (String(input).includes("/models/discover")) {
            return jsonResponse({ ...DISCOVERY_FILLED, available: rows });
          }
          return base(input, init);
        }),
      );
      renderScreen(<AdminModels />);
      await user.click(screen.getByRole("button", { name: "Discover from providers" }));
      await openCatalogue(user);
      await waitFor(() => expect(screen.getByText(rows[0]!.suggested_name)).toBeInTheDocument());
      return { user, calls };
    };

    it("offers optional cache fields on ticked chat and embedding rows, not OCR, and sends what is typed", async () => {
      const { user, calls } = await setup([
        unpriced("provider/chatty"),
        unpriced("provider/embedder", "embedding"),
        unpriced("provider/reader", "ocr"),
      ]);
      await user.click(screen.getByRole("checkbox", { name: "Import chatty" }));
      await user.click(
        screen.getByRole("checkbox", { name: "Import embedder" }),
      );
      await user.click(screen.getByRole("checkbox", { name: "Import reader" }));
      // Chat and embedding: a pair of cache fields each. OCR is priced per page: none.
      expect(screen.getAllByLabelText("Cache read, per million tokens")).toHaveLength(2);
      expect(screen.getAllByLabelText("Cache write, per million tokens")).toHaveLength(2);
      expect(
        screen.getAllByText(
          "Leave empty to bill cached tokens at the input rate.",
        ),
      ).toHaveLength(2);

      const inputs = screen.getAllByLabelText("Input, per million tokens");
      await user.type(inputs[0]!, "1.5");
      await user.type(screen.getByLabelText("Output, per million tokens"), "6");
      await user.type(inputs[1]!, "0.1");
      await user.type(
        screen.getAllByLabelText("Cache read, per million tokens")[0]!,
        "0.15",
      );
      await user.type(
        screen.getAllByLabelText("Cache write, per million tokens")[0]!,
        "1.875",
      );
      await user.type(
        screen.getAllByLabelText("Cache read, per million tokens")[1]!,
        "0.01",
      );
      await user.type(screen.getByLabelText("Per page"), "0.002");
      await user.click(screen.getByRole("button", { name: /^Import/ }));
      await waitFor(() => expect(calls.importBodies).toHaveLength(1));
      const bodies = calls.importBodies![0]!.models;
      expect(
        bodies.find((x) => x.upstream_model === "provider/chatty")
          ?.manual_price,
      ).toEqual({
        input_per_mtok: "1.5",
        output_per_mtok: "6",
        cache_read_per_mtok: "0.15",
        cache_write_per_mtok: "1.875",
      });
      expect(
        bodies.find((x) => x.upstream_model === "provider/embedder")
          ?.manual_price,
      ).toEqual({
        input_per_mtok: "0.1",
        cache_read_per_mtok: "0.01",
      });
      expect(
        bodies.find((x) => x.upstream_model === "provider/reader")
          ?.manual_price,
      ).toEqual({
        per_page: "0.002",
      });
    });

    it("asks a transcription row for a rate per minute of audio and sends it", async () => {
      const { user, calls } = await setup([
        unpriced("provider/whisper-large", "transcription"),
      ]);
      await user.click(screen.getByRole("checkbox", { name: "Import whisper-large" }));
      // Priced per minute: no token rates, no cache fields, no page rate.
      expect(screen.queryByLabelText("Input, per million tokens")).not.toBeInTheDocument();
      expect(screen.queryByLabelText("Per page")).not.toBeInTheDocument();
      expect(screen.queryByLabelText("Cache read, per million tokens")).not.toBeInTheDocument();
      await user.type(screen.getByLabelText("Per minute of audio"), "0.006");
      await user.click(screen.getByRole("button", { name: /^Import/ }));
      await waitFor(() => expect(calls.importBodies).toHaveLength(1));
      expect(calls.importBodies![0]!.models[0]?.manual_price).toEqual({
        per_minute: "0.006",
      });
    });

    it("asks an image row for a rate per image and an optional one per extra megapixel", async () => {
      const { user, calls } = await setup([unpriced("provider/sdxl", "image")]);
      await user.click(screen.getByRole("checkbox", { name: "Import sdxl" }));
      // Import is held until a per-image or an input rate is given.
      expect(screen.getByRole("button", { name: /^Import/ })).toBeDisabled();
      await user.type(screen.getByLabelText("Per image"), "0.02");
      await user.type(screen.getByLabelText("Per extra megapixel (optional)"), "0.001");
      await user.click(screen.getByRole("button", { name: /^Import/ }));
      await waitFor(() => expect(calls.importBodies).toHaveLength(1));
      expect(calls.importBodies![0]!.models[0]?.manual_price).toEqual({
        per_image: "0.02",
        per_extra_megapixel: "0.001",
      });
    });

    it("takes a token rate for an image model instead of a per-image one", async () => {
      const { user, calls } = await setup([unpriced("provider/gpt-image", "image")]);
      await user.click(screen.getByRole("checkbox", { name: "Import gpt-image" }));
      await user.type(screen.getByLabelText("Input, per million tokens"), "5");
      await user.type(screen.getByLabelText("Output, per million tokens"), "40");
      await user.click(screen.getByRole("button", { name: /^Import/ }));
      await waitFor(() => expect(calls.importBodies).toHaveLength(1));
      expect(calls.importBodies![0]!.models[0]?.manual_price).toEqual({
        input_per_mtok: "5",
        output_per_mtok: "40",
      });
    });

    it("holds an image row with half a token price, with or without a picture rate", async () => {
      const { user } = await setup([unpriced("provider/gpt-image", "image")]);
      await user.click(screen.getByRole("checkbox", { name: "Import gpt-image" }));
      await user.type(screen.getByLabelText("Input, per million tokens"), "5");
      expect(screen.getByRole("button", { name: /^Import/ })).toBeDisabled();
      await user.type(screen.getByLabelText("Per image"), "0.02");
      expect(screen.getByRole("button", { name: /^Import/ })).toBeDisabled();
      await user.type(screen.getByLabelText("Output, per million tokens"), "40");
      expect(screen.getByRole("button", { name: /^Import/ })).toBeEnabled();
    });

    it("omits an empty cache field, and blocks a malformed one", async () => {
      const { user, calls } = await setup([unpriced("provider/chatty")]);
      await user.click(screen.getByRole("checkbox", { name: "Import chatty" }));
      await user.type(await screen.findByLabelText("Input, per million tokens"), "1");
      await user.type(screen.getByLabelText("Output, per million tokens"), "2");
      await user.type(screen.getByLabelText("Cache read, per million tokens"), "abc");
      expect(screen.getByRole("button", { name: /^Import/ })).toBeDisabled();
      await user.clear(screen.getByLabelText("Cache read, per million tokens"));
      await user.click(screen.getByRole("button", { name: /^Import/ }));
      await waitFor(() => expect(calls.importBodies).toHaveLength(1));
      expect(calls.importBodies![0]!.models[0]!.manual_price).toEqual({
        input_per_mtok: "1",
        output_per_mtok: "2",
      });
    });

    it("copies the cache rates with the rest of the price", async () => {
      const { user, calls } = await setup([
        unpriced("provider/cheap-a"),
        unpriced("provider/cheap-b"),
      ]);
      await user.click(screen.getByRole("checkbox", { name: "Import cheap-a" }));
      await user.click(screen.getByRole("checkbox", { name: "Import cheap-b" }));
      await user.type((await screen.findAllByLabelText("Input, per million tokens"))[0]!, "0.5");
      await user.type(screen.getAllByLabelText("Output, per million tokens")[0]!, "2");
      await user.type(screen.getAllByLabelText("Cache read, per million tokens")[0]!, "0.05");
      await user.click(
        await screen.findByRole("button", { name: /apply this price to all ticked/i }),
      );
      expect(screen.getAllByLabelText("Cache read, per million tokens")[1]).toHaveValue("0.05");
      await user.click(screen.getByRole("button", { name: /^Import/ }));
      await waitFor(() => expect(calls.importBodies).toHaveLength(1));
      for (const entry of calls.importBodies![0]!.models) {
        expect(entry.manual_price).toEqual({
          input_per_mtok: "0.5",
          output_per_mtok: "2",
          cache_read_per_mtok: "0.05",
        });
      }
    });
  });
});

/** A price with only the rates a test names; the rest are absent, as the API sends them. */
function price(overrides: Partial<Price> = {}): Price {
  return { ...model().current_price!, ...overrides };
}

function alias(overrides: Partial<AdminAlias> = {}): AdminAlias {
  const target = { id: "m1", name: "fast-summariser", kind: "chat", is_active: true, available: true, unavailable_reason: null, breaker_state: "closed", position: 0, weight: 1 };
  return {
    id: "a1",
    name: "code",
    display_name: null,
    description: null,
    kind: "chat",
    is_active: true,
    is_public: false,
    granted_to: ["research"],
    granted_to_users: [],
    created_at: "2026-08-01T10:00:00Z",
    route_rule: "first_available",
    route_price_input_weight: 1,
    route_price_output_weight: 1,
    route_sticky_ttl_seconds: 0,
    status: "available",
    unavailable_reason: null,
    target,
    targets: [target],
    ...overrides,
  } as AdminAlias;
}

const table = () => within(screen.getByRole("table"));

describe("AdminModels: the catalogue view (P45)", () => {
  it("keeps the selected kind in the URL, so a reload lands on the same tab", async () => {
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      routes([model(), model({ id: "m2", name: "whisper-small", kind: "transcription" })]),
    );
    renderScreen(<AdminModels />, "/?kind=transcription");

    // Opened on the tab the link names, not on the first one.
    await waitFor(() => expect(screen.getByText("whisper-small")).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: /^Transcription/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.queryByText("fast-summariser")).not.toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: /^Chat/ }));
    expect(location.search).toBe("?kind=chat");
    expect(await screen.findByText("fast-summariser")).toBeInTheDocument();
  });

  it("falls back to the first tab when the URL names a kind with nothing in it", async () => {
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />, "/?kind=image");

    await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: /^Chat/ })).toHaveAttribute("aria-selected", "true");
  });

  it("counts, in amber, the models of a kind that need a price", async () => {
    vi.stubGlobal(
      "fetch",
      routes([
        model(),
        model({ id: "m2", name: "unpriced-a", current_price: null }),
        model({ id: "m3", name: "unpriced-b", current_price: null }),
        // Switched off: not counted — its price is not what keeps it from serving.
        model({ id: "m4", name: "off", current_price: null, is_active: false }),
        model({ id: "m5", name: "vec", kind: "embedding" }),
      ]),
    );
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
    const chat = screen.getByRole("tab", { name: /^Chat/ });
    expect(within(chat).getByRole("img", { name: "2 need a price" })).toHaveTextContent("2");
    // Nothing unpriced in embeddings, so no amber count there.
    expect(
      within(screen.getByRole("tab", { name: /^Embeddings/ })).queryByRole("img"),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["chat", ["In / Mtok", "Out / Mtok"], price({ input_per_mtok: "0.270000", output_per_mtok: "1.100000" }), ["€0.27", "€1.10"]],
    ["embedding", ["Price / Mtok"], price({ input_per_mtok: "0.020000" }), ["€0.02"]],
    ["rerank", ["Price / Mtok"], price({ input_per_mtok: "0.050000" }), ["€0.05"]],
    ["decision", ["Price / Mtok"], price({ input_per_mtok: "0.040000" }), ["€0.04"]],
    ["transcription", ["Per minute"], price({ per_minute: "0.0053" }), ["€0.0053"]],
    ["speech", ["Price"], price({ input_per_mtok: "0", per_mchar: "15" }), ["€15.00"]],
    ["speech", ["Price"], price({ input_per_mtok: "0.02" }), ["€0.02"]],
    ["speech", ["Price"], price({ input_per_mtok: "0.03", per_mchar: "0" }), ["€0.03"]],
    ["ocr", ["Per page"], price({ per_page: "0.001" }), ["€0.001"]],
    ["image", ["Per image"], price({ per_image: "0.004" }), ["€0.004"]],
    // Stated as zero: free, not "No price".
    ["image", ["Per image"], price({ input_per_mtok: "0", output_per_mtok: "0", per_image: "0" }), ["€0.00"]],
  ] as const)(
    "prices a %s model in its own unit",
    async (kind, headers, current_price, shown) => {
      vi.stubGlobal("fetch", routes([model({ kind, current_price })]));
      renderScreen(<AdminModels />);

      await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
      for (const header of headers) {
        expect(table().getByRole("columnheader", { name: header })).toBeInTheDocument();
      }
      for (const amount of shown) expect(table().getByText(amount)).toBeInTheDocument();
      // The unit of another kind is not on this table.
      if (kind !== "chat") {
        expect(table().queryByRole("columnheader", { name: "Out / Mtok" })).not.toBeInTheDocument();
      }
    },
  );

  it("does not read a token price as the per-minute or per-page price", async () => {
    // A transcription model whose price row carries only token rates is
    // metered on a number nobody set: it needs a price, it is not €1.00.
    vi.stubGlobal(
      "fetch",
      routes([model({ kind: "transcription" }), model({ id: "m2", name: "reader", kind: "ocr" })]),
    );
    renderScreen(<AdminModels />);

    // OCR is the first tab; the transcription model is on the other.
    await waitFor(() => expect(screen.getByText("reader")).toBeInTheDocument());
    expect(table().getByText("No price")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("tab", { name: /^Transcription/ }));
    expect(table().getByText("No price")).toBeInTheDocument();
    expect(table().queryByText("€1.00")).not.toBeInTheDocument();
  });

  it("shows Free (self-hosted) for a zero price on a self-hosted provider, and a plain zero elsewhere", async () => {
    vi.stubGlobal(
      "fetch",
      routes([
        model({
          id: "m1",
          name: "local-whisper",
          kind: "transcription",
          provider_id: "pr-local",
          provider_name: "Local",
          provider_self_hosted: true,
          current_price: price({ per_minute: "0" }),
        }),
        model({
          id: "m2",
          name: "paid-for-zero",
          kind: "transcription",
          current_price: price({ per_minute: "0" }),
        }),
      ]),
    );
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("local-whisper")).toBeInTheDocument());
    expect(table().getAllByText("Free (self-hosted)")).toHaveLength(1);
    const rowOf = (name: string) => screen.getByText(name).closest("tr")!;
    expect(within(rowOf("local-whisper")).getByText("Free (self-hosted)")).toBeInTheDocument();
    expect(within(rowOf("paid-for-zero")).queryByText("Free (self-hosted)")).not.toBeInTheDocument();
    expect(within(rowOf("paid-for-zero")).getByText("€0.00")).toBeInTheDocument();
  });

  it("gives each row one status, with the reason as its tooltip", async () => {
    vi.stubGlobal(
      "fetch",
      routes([
        model({ id: "m1", name: "serves" }),
        model({ id: "m2", name: "unpriced", current_price: null }),
        model({ id: "m3", name: "orphaned", provider_is_active: false }),
        model({ id: "m4", name: "switched-off", is_active: false }),
        // Both off: the administrator's own switch is the one to show.
        model({ id: "m5", name: "both-off", is_active: false, provider_is_active: false, current_price: null }),
      ]),
    );
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("serves")).toBeInTheDocument());
    const statusOf = (name: string) => {
      const cells = within(screen.getByText(name).closest("tr")!).getAllByRole("cell");
      return cells[cells.length - 2]!;
    };
    expect(statusOf("serves")).toHaveTextContent(/^Active$/);
    expect(statusOf("unpriced")).toHaveTextContent(/^Needs a price$/);
    expect(statusOf("orphaned")).toHaveTextContent(/^Provider off$/);
    expect(statusOf("switched-off")).toHaveTextContent(/^Inactive$/);
    expect(statusOf("both-off")).toHaveTextContent(/^Inactive$/);
    // The reason is the tooltip, and the old badge cluster is gone: one pill.
    expect(within(statusOf("orphaned")).getByTitle(/provider is switched off/i)).toBeInTheDocument();
    expect(within(statusOf("unpriced")).getByTitle(/No price/)).toBeInTheDocument();
    expect(within(statusOf("serves")).getAllByText(/./)).toHaveLength(1);
  });

  it("shows access in its own column: Public, groups, users, or a dash", async () => {
    vi.stubGlobal(
      "fetch",
      routes([
        model({ id: "m1", name: "open", is_public: true, granted_to: [] }),
        model({ id: "m2", name: "one-group", granted_to: ["research"] }),
        model({ id: "m3", name: "mixed", granted_to: ["a", "b"], granted_to_users: ["x@y.test"] }),
        model({ id: "m4", name: "no-one", granted_to: [] }),
      ]),
    );
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("open")).toBeInTheDocument());
    expect(table().getByRole("columnheader", { name: "Access" })).toBeInTheDocument();
    const access = (name: string) => within(screen.getByText(name).closest("tr")!).getAllByRole("cell")[4]!;
    expect(access("open")).toHaveTextContent("Public");
    expect(access("one-group")).toHaveTextContent("1 group");
    expect(access("mixed")).toHaveTextContent("2 groups · 1 user");
    expect(access("no-one")).toHaveTextContent("Nobody");
  });

  it("groups rows by provider, tagged local, EU and router, with a count each", async () => {
    vi.stubGlobal(
      "fetch",
      routes(
        [
          model({ id: "m1", name: "a1", provider_id: "p-local", provider_name: "Local box", provider_self_hosted: true }),
          model({ id: "m2", name: "b1", provider_id: "p-eu", provider_name: "Euro AI" }),
          model({ id: "m3", name: "b2", provider_id: "p-eu", provider_name: "Euro AI" }),
          model({ id: "m4", name: "c1", provider_id: "p-r", provider_name: "Hub", provider_kind: "router" }),
        ],
        {},
        { bodies: [] },
        {
          providers: [
            { id: "p-eu", name: "Euro AI", kind: "provider", catalogue: { region: "eu" } },
            { id: "p-r", name: "Hub", kind: "router", catalogue: { region: "various" } },
          ],
        },
      ),
    );
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("a1")).toBeInTheDocument());
    const group = (name: string) => screen.getByRole("button", { name: new RegExp(name) });
    expect(group("Local box")).toHaveTextContent("Local");
    expect(group("Local box")).not.toHaveTextContent("EU");
    expect(group("Euro AI")).toHaveTextContent("EU");
    expect(group("Euro AI")).toHaveTextContent("2 models");
    expect(group("Hub")).toHaveTextContent("Router");
    expect(group("Hub")).not.toHaveTextContent("EU");
  });

  it("collapses and expands a provider group, from the keyboard too", async () => {
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      routes([
        model({ id: "m1", name: "kept", provider_id: "p1", provider_name: "Alpha" }),
        model({ id: "m2", name: "hidden-soon", provider_id: "p2", provider_name: "Beta" }),
      ]),
    );
    renderScreen(<AdminModels />);

    const beta = await screen.findByRole("button", { name: /Beta/ });
    expect(beta).toHaveAttribute("aria-expanded", "true");
    await user.click(beta);
    expect(beta).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("hidden-soon")).not.toBeInTheDocument();
    // The other group is untouched.
    expect(screen.getByText("kept")).toBeInTheDocument();

    // Keyboard: focus lands on the header, Enter and Space both toggle it.
    beta.focus();
    await user.keyboard("{Enter}");
    expect(screen.getByText("hidden-soon")).toBeInTheDocument();
    await user.keyboard(" ");
    expect(screen.queryByText("hidden-soon")).not.toBeInTheDocument();
  });

  it("lists no alias among the models and counts none, but says where they are", async () => {
    vi.stubGlobal(
      "fetch",
      routes(
        [model()],
        {},
        { bodies: [] },
        { aliases: [alias(), alias({ id: "a2", name: "other-alias" })] },
      ),
    );
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
    // An alias is a name, not a model of a provider: no row, no "alias →" text,
    // and it does not add to the Chat tab's count.
    expect(screen.queryByText("code")).not.toBeInTheDocument();
    expect(screen.queryByText(/alias →/)).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^Chat/ })).toHaveTextContent("1");
    expect(screen.getAllByRole("button", { name: /acme/ })).toHaveLength(1);
    // One muted line, linking to where aliases are edited.
    const note = await screen.findByText(/aliases are on the/);
    expect(note).toHaveTextContent("2 aliases are on the Routing tab.");
    expect(within(note).getByRole("link", { name: "Routing tab" })).toHaveAttribute(
      "href",
      "/admin/routing",
    );
  });

  it("says nothing about aliases when there are none", async () => {
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);
    await waitFor(() => expect(screen.getByText("fast-summariser")).toBeInTheDocument());
    expect(screen.queryByText(/Routing tab/)).not.toBeInTheDocument();
  });

  it("filters by provider, by status and to local providers only, on the server", async () => {
    const user = userEvent.setup({ delay: null });
    const calls = { modelUrls: [] as string[] };
    const pr = (id: string, name: string) => ({ id, name, kind: "provider", catalogue: null });
    vi.stubGlobal(
      "fetch",
      routes(
        [
          model({ id: "m1", name: "on-local", provider_id: "p1", provider_name: "Local box", provider_self_hosted: true }),
          model({ id: "m2", name: "on-cloud", provider_id: "p2", provider_name: "Cloud" }),
          model({ id: "m3", name: "cloud-unpriced", provider_id: "p2", provider_name: "Cloud", current_price: null }),
        ],
        calls,
        { bodies: [] },
        { providers: [pr("p1", "Local box"), pr("p2", "Cloud")] },
      ),
    );
    renderScreen(<AdminModels />);
    await waitFor(() => expect(screen.getByText("on-local")).toBeInTheDocument());
    const lastAsk = () => new URL(calls.modelUrls.at(-1)!, "http://x").searchParams;

    await user.selectOptions(screen.getByLabelText("Provider"), "p2");
    await waitFor(() => expect(screen.queryByText("on-local")).not.toBeInTheDocument());
    expect(screen.getByText("on-cloud")).toBeInTheDocument();
    expect(lastAsk().get("provider_id")).toBe("p2");

    await user.selectOptions(screen.getByLabelText("Status"), "needs_price");
    await waitFor(() => expect(screen.queryByText("on-cloud")).not.toBeInTheDocument());
    expect(screen.getByText("cloud-unpriced")).toBeInTheDocument();
    expect(lastAsk().get("status")).toBe("needs_price");
    expect(lastAsk().get("kind")).toBe("chat");

    // Nothing left: said, not a blank table. (The tabs vanish with it, since
    // the counts are over what the filters match.)
    await user.selectOptions(screen.getByLabelText("Provider"), "p1");
    expect(await screen.findByText(/No model/)).toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText("Provider"), "");
    await user.selectOptions(screen.getByLabelText("Status"), "");
    await user.click(screen.getByRole("checkbox", { name: "Local only" }));
    await waitFor(() => expect(screen.queryByText("on-cloud")).not.toBeInTheDocument());
    expect(screen.getByText("on-local")).toBeInTheDocument();
    expect(lastAsk().get("local")).toBe("true");
  });

  it("counts and pages over the whole catalogue, not the page it loaded", async () => {
    // 120 chat models and 3 transcription ones, 50 to a page: the tabs say
    // 120 and 3, the table shows 50, and the second page is the server's.
    const user = userEvent.setup({ delay: null });
    const many = [
      ...Array.from({ length: 120 }, (_, n) =>
        model({ id: `c${n}`, name: `chat-${String(n).padStart(3, "0")}`, current_price: n < 7 ? null : model().current_price }),
      ),
      ...Array.from({ length: 3 }, (_, n) =>
        model({ id: `t${n}`, name: `whisper-${n}`, kind: "transcription" }),
      ),
    ];
    const calls = { modelUrls: [] as string[] };
    vi.stubGlobal("fetch", routes(many, calls));
    renderScreen(<AdminModels />);

    await waitFor(() => expect(screen.getByText("chat-000")).toBeInTheDocument());
    const chat = screen.getByRole("tab", { name: /^Chat/ });
    expect(chat).toHaveTextContent("120");
    expect(within(chat).getByRole("img", { name: "7 need a price" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /^Transcription/ })).toHaveTextContent("3");
    expect(screen.queryByText("chat-050")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /next/i }));
    await waitFor(() => expect(screen.getByText("chat-050")).toBeInTheDocument());
    const ask = new URL(calls.modelUrls.at(-1)!, "http://x").searchParams;
    expect(ask.get("offset")).toBe("50");
    expect(ask.get("kind")).toBe("chat");
    // Counts did not shrink to the page.
    expect(screen.getByRole("tab", { name: /^Chat/ })).toHaveTextContent("120");
  });

  it("asks the server for the selected kind only, and for the counts without a kind", async () => {
    const calls = { modelUrls: [] as string[] };
    vi.stubGlobal(
      "fetch",
      routes([model(), model({ id: "m2", name: "whisper", kind: "transcription" })], calls),
    );
    renderScreen(<AdminModels />, "/?kind=transcription");
    await waitFor(() => expect(screen.getByText("whisper")).toBeInTheDocument());
    const asks = calls.modelUrls.map((url) => new URL(url, "http://x").searchParams);
    expect(asks.some((ask) => ask.get("kind") === "transcription" && ask.get("catalogue") === "true")).toBe(true);
    // The counts request never narrows by kind or status, or the other tabs would empty.
    expect(asks.filter((ask) => ask.get("limit") === "1").every((ask) => !ask.get("kind") && !ask.get("status"))).toBe(true);
  });

  it("lays a row out as a stacked block on a phone, with the whole menu in reach", async () => {
    // jsdom does no layout, so the no-overflow measurement is made in a real
    // browser (the 390px screenshots); this pins the contract it relies on: the
    // row is a wrapping flex block below `sm`, nothing is a wide table cell, and
    // Edit is inside the row's menu for when the button is dropped.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);
    const row = (await screen.findByText("fast-summariser")).closest("tr")!;
    expect(row.className).toContain("max-sm:flex");
    expect(row.className).toContain("max-sm:flex-wrap");
    expect(screen.getByRole("table").className).toContain("max-sm:block");
    await user.click(within(row).getByRole("button", { name: /^Actions for / }));
    expect(await screen.findByRole("menuitem", { name: "Edit" })).toBeInTheDocument();
  });

  it("makes Discover from providers the primary button and Add model manually the secondary", async () => {
    vi.stubGlobal("fetch", routes([model()]));
    renderScreen(<AdminModels />);

    const discover = await screen.findByRole("button", { name: "Discover from providers" });
    const add = screen.getByRole("button", { name: "Add model manually" });
    expect(discover.className).toContain("bg-accent-solid");
    expect(add.className).not.toContain("bg-accent-solid");
  });

  describe("discovery search and filters", () => {
    // An Eden-AI-shaped list: ~60 rows over five kinds, a few vendors repeated
    // across kinds so a search has to narrow rather than merely find.
    const row = (
      upstream: string,
      kind = "chat",
      over: Partial<CatalogueDiscovery["available"][number]> = {},
    ): CatalogueDiscovery["available"][number] => ({
      upstream_model: upstream,
      warnings: [],
      suggested_name: upstream.split("/").pop()!,
      input_per_mtok: "1.000000000000",
      output_per_mtok: "2.000000000000",
      per_page: null,
      per_minute: null,
      per_mchar: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_search: null,
      per_image: null,
      per_extra_megapixel: null,
      currency: "USD",
      context_window: null,
      kind: kind as "chat",
      input_modalities: [],
      output_modalities: [],
      supported_features: [],
      blocked_reason: null,
      price_source: "provider",
      price_lists: [],
      max_input_tokens: null,
      max_output_tokens: null,
      ...over,
    });
    const unpriced = (upstream: string, kind = "chat") =>
      row(upstream, kind, {
        input_per_mtok: null,
        output_per_mtok: null,
        price_source: null,
        blocked_reason: "the provider publishes no price: enter one to import it",
      });
    const ROWS = [
      ...["small-latest", "large-latest", "medium-latest", "nemo", "codestral"].map((n) =>
        row(`mistral/${n}`),
      ),
      ...Array.from({ length: 20 }, (_, i) => row(`openai/gpt-${i + 1}`)),
      ...Array.from({ length: 12 }, (_, i) => row(`anthropic/claude-${i + 1}`)),
      ...Array.from({ length: 8 }, (_, i) => row(`google/gemini-${i + 1}`)),
      ...["openai/text-embedding-3", "mistral/mistral-embed", "cohere/embed-v4"].map((id) =>
        row(id, "embedding"),
      ),
      ...["openai/whisper-1", "google/chirp-2", "deepgram/nova-3"].map((id) =>
        row(id, "transcription"),
      ),
      ...["mistral/mistral-ocr-latest", "google/document-ai"].map((id) => row(id, "ocr")),
      row("openai/dall-e-3", "image"),
      row("stability/sd3", "image"),
      // Offered, but refused with a reason that no typed price can fix.
      row("vendor/locked", "chat", { blocked_reason: "not available in this region" }),
      unpriced("mistral/unpriced-small"),
    ];

    const setup = async () => {
      const user = userEvent.setup({ delay: null });
      const calls: {
        importBodies?: { models: { upstream_model: string; manual_price?: unknown }[] }[];
      } = {};
      const base = routes([model()], calls);
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          if (String(input).includes("/models/discover")) {
            return jsonResponse({ ...DISCOVERY, provider_model_count: ROWS.length, available: ROWS });
          }
          return base(input, init);
        }),
      );
      renderScreen(<AdminModels />);
      await user.click(screen.getByRole("button", { name: "Discover from providers" }));
      await openCatalogue(user);
      const dialog = await screen.findByRole("dialog");
      await within(dialog).findByText(/57 of 57 shown/);
      return { user, calls, dialog };
    };
    const search = (dialog: HTMLElement) =>
      within(dialog).getByRole("searchbox", { name: "Search the provider's models" });
    const checkboxCount = (dialog: HTMLElement) =>
      within(dialog).queryAllByRole("checkbox", { name: /^Import / }).length;

    it("shows every row and the totals before anything is typed", async () => {
      const { dialog } = await setup();
      expect(ROWS.length).toBe(57);
      expect(within(dialog).getByText(/57 of 57 shown/)).toBeInTheDocument();
      expect(checkboxCount(dialog)).toBe(57);
    });

    it("narrows the rows to a search, whatever the case, and counts them", async () => {
      const { user, dialog } = await setup();
      await user.type(search(dialog), "MISTRAL");
      // 5 chat + embed + ocr + unpriced chat
      expect(within(dialog).getByText(/8 of 57 shown/)).toBeInTheDocument();
      expect(checkboxCount(dialog)).toBe(8);
      expect(within(dialog).queryByLabelText("Import gpt-1")).not.toBeInTheDocument();
    });

    it("needs every word: 'mistral small' and 'openai whisper' find one row each", async () => {
      const { user, dialog } = await setup();
      await user.type(search(dialog), "mistral small");
      expect(within(dialog).getAllByRole("checkbox", { name: /^Import / }).map((c) => c.getAttribute("aria-label"))).toEqual([
        "Import small-latest",
        "Import unpriced-small",
      ]);
      await user.clear(search(dialog));
      await user.type(search(dialog), "openai whisper");
      expect(within(dialog).getByText(/1 of 57 shown/)).toBeInTheDocument();
      expect(within(dialog).getByLabelText("Import whisper-1")).toBeInTheDocument();
    });

    it("matches across / and -, as typed or spaced", async () => {
      const { user, dialog } = await setup();
      await user.type(search(dialog), "openai/whisper-1");
      expect(within(dialog).getByText(/1 of 57 shown/)).toBeInTheDocument();
      await user.clear(search(dialog));
      await user.type(search(dialog), "text embedding");
      expect(within(dialog).getByLabelText("Import text-embedding-3")).toBeInTheDocument();
    });

    it("offers only the kinds present, with counts that follow the search, and filters by them", async () => {
      const { user, dialog } = await setup();
      const group = within(dialog).getByRole("group", { name: "Filter by kind" });
      expect(within(group).getByRole("button", { name: "All (57)" })).toBeInTheDocument();
      expect(within(group).getByRole("button", { name: "chat (47)" })).toBeInTheDocument();
      expect(within(group).getByRole("button", { name: "embedding (3)" })).toBeInTheDocument();
      expect(within(group).getByRole("button", { name: "transcription (3)" })).toBeInTheDocument();
      expect(within(group).getByRole("button", { name: "ocr (2)" })).toBeInTheDocument();
      expect(within(group).getByRole("button", { name: "image (2)" })).toBeInTheDocument();
      expect(within(group).queryByRole("button", { name: /rerank/ })).not.toBeInTheDocument();

      await user.click(within(group).getByRole("button", { name: "transcription (3)" }));
      expect(within(dialog).getByText(/3 of 57 shown/)).toBeInTheDocument();
      await user.type(search(dialog), "google");
      expect(within(dialog).getByText(/1 of 57 shown/)).toBeInTheDocument();
      // Counts follow the search; kinds with nothing left drop out.
      expect(within(group).queryByRole("button", { name: /embedding/ })).not.toBeInTheDocument();
      expect(within(group).getByRole("button", { name: "chat (8)" })).toBeInTheDocument();
    });

    it("keeps ticked rows through other searches and imports all of them, hidden ones too", async () => {
      const { user, calls, dialog } = await setup();
      await user.type(search(dialog), "whisper");
      await user.click(within(dialog).getByLabelText("Import whisper-1"));
      await user.clear(search(dialog));
      await user.type(search(dialog), "claude-3");
      await user.click(within(dialog).getByLabelText("Import claude-3"));
      await user.clear(search(dialog));
      await user.type(search(dialog), "nova");
      // Neither ticked row is on screen; both are counted.
      expect(within(dialog).queryByLabelText("Import whisper-1")).not.toBeInTheDocument();
      expect(within(dialog).getByText(/2 selected/)).toBeInTheDocument();

      await user.click(within(dialog).getByRole("button", { name: /^Import 2/ }));
      await waitFor(() => expect(calls.importBodies).toHaveLength(1));
      expect(calls.importBodies![0]!.models.map((x) => x.upstream_model).sort()).toEqual([
        "anthropic/claude-3",
        "openai/whisper-1",
      ]);
    });

    it("shows only the selected rows on request", async () => {
      const { user, dialog } = await setup();
      await user.click(within(dialog).getByLabelText("Import nemo"));
      await user.click(within(dialog).getByLabelText("Import gpt-4"));
      await user.click(within(dialog).getByRole("checkbox", { name: "Show only selected" }));
      expect(within(dialog).getByText(/2 of 57 shown/)).toBeInTheDocument();
      expect(checkboxCount(dialog)).toBe(2);
    });

    it("selects all shown: only visible rows, and not the one that cannot be imported", async () => {
      const { user, calls, dialog } = await setup();
      await user.click(within(dialog).getByLabelText("Import nemo"));
      await user.type(search(dialog), "google");
      await user.click(within(dialog).getByRole("button", { name: "Select all shown" }));
      expect(within(dialog).getByText(/11 selected/)).toBeInTheDocument();
      await user.clear(search(dialog));
      await user.type(search(dialog), "vendor");
      expect(within(dialog).getByLabelText("Import locked")).toBeDisabled();
      expect(within(dialog).getByRole("button", { name: "Select all shown" })).toBeDisabled();
      await user.clear(search(dialog));
      await user.click(within(dialog).getByRole("button", { name: /^Import 11/ }));
      await waitFor(() => expect(calls.importBodies).toHaveLength(1));
      const sent = calls.importBodies![0]!.models.map((x) => x.upstream_model);
      expect(sent).toHaveLength(11);
      expect(sent.every((id) => id === "mistral/nemo" || id.startsWith("google/"))).toBe(true);
      expect(sent).not.toContain("openai/gpt-1");
      expect(sent).not.toContain("vendor/locked");
    });

    it("says nothing matches, with a button that clears the search", async () => {
      const { user, dialog } = await setup();
      await user.type(search(dialog), "zzz-nothing");
      expect(within(dialog).getByText("No models match “zzz-nothing”.")).toBeInTheDocument();
      expect(within(dialog).getByText(/0 of 57 shown/)).toBeInTheDocument();
      expect(checkboxCount(dialog)).toBe(0);
      await user.click(within(dialog).getByRole("button", { name: "Clear search and filters" }));
      expect(search(dialog)).toHaveValue("");
      expect(checkboxCount(dialog)).toBe(57);
    });

    it("Escape empties the search without closing the dialog", async () => {
      const { user, dialog } = await setup();
      await user.type(search(dialog), "mistral");
      await user.keyboard("{Escape}");
      expect(search(dialog)).toHaveValue("");
      expect(screen.getByRole("dialog")).toBeInTheDocument();
      expect(checkboxCount(dialog)).toBe(57);
    });

    it("keeps a price typed on an unpriced row while the row is searched away", async () => {
      const { user, calls, dialog } = await setup();
      await user.type(search(dialog), "unpriced-small");
      await user.click(within(dialog).getByLabelText("Import unpriced-small"));
      await user.type(within(dialog).getByLabelText("Input, per million tokens"), "0.7");
      await user.type(within(dialog).getByLabelText("Output, per million tokens"), "2.1");
      await user.clear(search(dialog));
      await user.type(search(dialog), "nemo");
      expect(within(dialog).queryByLabelText("Input, per million tokens")).not.toBeInTheDocument();
      await user.clear(search(dialog));
      await user.type(search(dialog), "unpriced");
      expect(within(dialog).getByLabelText("Input, per million tokens")).toHaveValue("0.7");
      await user.clear(search(dialog));
      // Hidden or not, the draft is what goes with the import.
      await user.type(search(dialog), "nemo");
      await user.click(within(dialog).getByRole("button", { name: /^Import 1/ }));
      await waitFor(() => expect(calls.importBodies).toHaveLength(1));
      expect(calls.importBodies![0]!.models[0]).toMatchObject({
        upstream_model: "mistral/unpriced-small",
        manual_price: { input_per_mtok: "0.7", output_per_mtok: "2.1" },
      });
    });
  });

  describe("discovery entries: prices in the kind's own units, on two lines", () => {
    const entry = (
      upstream: string,
      kind: string,
      over: Partial<CatalogueDiscovery["available"][number]> = {},
    ): CatalogueDiscovery["available"][number] => ({
      upstream_model: upstream,
      warnings: [],
      suggested_name: upstream.split("/").pop()!,
      input_per_mtok: "0.000000000000",
      output_per_mtok: "0.000000000000",
      per_page: null,
      per_minute: null,
      per_mchar: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_search: null,
      per_image: null,
      per_extra_megapixel: null,
      currency: "USD",
      context_window: null,
      kind: kind as "chat",
      input_modalities: [],
      output_modalities: [],
      supported_features: [],
      blocked_reason: null,
      price_source: "provider",
      price_lists: [],
      max_input_tokens: null,
      max_output_tokens: null,
      ...over,
    });

    const ROWS = [
      entry("anthropic/claude-sonnet", "chat", {
        input_per_mtok: "3.000000000000",
        output_per_mtok: "15.000000000000",
        cache_read_per_mtok: "0.300000000000",
        cache_write_per_mtok: "3.750000000000",
        context_window: 200000,
        supported_features: ["tools"],
      }),
      entry("openai/whisper-1", "transcription", { per_minute: "0.006000000000" }),
      entry("mistral/mistral-ocr", "ocr", { per_page: "0.001500000000" }),
      entry("stability/sd3", "image", { per_image: "0.040000000000", per_extra_megapixel: "0.010000000000" }),
      entry("openai/text-embedding-3", "embedding", { input_per_mtok: "0.100000000000" }),
      // Eden lists dozens of these with a token rate of 0/0 and no per-minute
      // price: not free, unpriced.
      entry("eden/no-price-asr", "transcription", {
        price_source: null,
        blocked_reason: "the provider publishes no price: enter one to import it",
        input_per_mtok: null,
        output_per_mtok: null,
        currency: null,
      }),
      entry("tavily/search", "search", { currency: null, input_per_mtok: null, output_per_mtok: null }),
    ];

    const open = async () => {
      const user = userEvent.setup({ delay: null });
      const base = routes([model()], {});
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          if (String(input).includes("/models/discover")) {
            return jsonResponse({ ...DISCOVERY, provider_model_count: ROWS.length, available: ROWS });
          }
          return base(input, init);
        }),
      );
      renderScreen(<AdminModels />);
      await user.click(screen.getByRole("button", { name: "Discover from providers" }));
      await openCatalogue(user);
      const dialog = await screen.findByRole("dialog");
      await within(dialog).findByText(/7 of 7 shown/);
      return { user, dialog };
    };
    /** The entry (list item) a model's tick box sits in. */
    const itemOf = (dialog: HTMLElement, name: string) =>
      within(dialog).getByRole("checkbox", { name: `Import ${name}` }).closest("li")!;

    it("prices a chat model in full: input, output and cache rates", async () => {
      const { dialog } = await open();
      const item = within(itemOf(dialog, "claude-sonnet"));
      expect(item.getByText("In $3.00 / Mtok")).toBeInTheDocument();
      expect(item.getByText(/Out \$15\.00 \/ Mtok/)).toBeInTheDocument();
      expect(item.getByText(/Cache read \$0\.30 \/ Mtok/)).toBeInTheDocument();
      expect(item.getByText(/Cache write \$3\.75 \/ Mtok/)).toBeInTheDocument();
    });

    it("prices a transcription model per minute, not as $0.00 / $0.00", async () => {
      const { dialog } = await open();
      const item = within(itemOf(dialog, "whisper-1"));
      expect(item.getByText("Per minute $0.006")).toBeInTheDocument();
      expect(item.queryByText(/\/ Mtok/)).not.toBeInTheDocument();
      expect(item.queryByText(/\$0\.00(?!\d)/)).not.toBeInTheDocument();
    });

    it("prices OCR per page and an image model per image", async () => {
      const { dialog } = await open();
      expect(within(itemOf(dialog, "mistral-ocr")).getByText("Per page $0.0015")).toBeInTheDocument();
      const image = within(itemOf(dialog, "sd3"));
      expect(image.getByText("Per image $0.04")).toBeInTheDocument();
      expect(image.getByText(/Per extra megapixel \$0\.01/)).toBeInTheDocument();
    });

    it("prices an embedding model on its input tokens only", async () => {
      const { dialog } = await open();
      const item = within(itemOf(dialog, "text-embedding-3"));
      expect(item.getByText("In $0.10 / Mtok")).toBeInTheDocument();
      expect(item.queryByText(/Out /)).not.toBeInTheDocument();
    });

    it("says a search tier is metered per request", async () => {
      const { dialog } = await open();
      expect(within(itemOf(dialog, "search")).getByText("per request")).toBeInTheDocument();
    });

    it("shows the No price yet chip, never $0.00, for a row with no rate in its unit", async () => {
      const { user, dialog } = await open();
      const item = within(itemOf(dialog, "no-price-asr"));
      expect(item.getByText("No price yet")).toBeInTheDocument();
      expect(item.getByText(/publishes no price/)).toBeInTheDocument();
      expect(item.queryByText(/\$/)).not.toBeInTheDocument();
      // The manual price fields still open on the entry once it is ticked.
      await user.click(within(dialog).getByRole("checkbox", { name: "Import no-price-asr" }));
      expect(within(itemOf(dialog, "no-price-asr")).getByLabelText("Per minute of audio")).toBeInTheDocument();
    });

    it("lays each model out as two lines in one entry, with no price column", async () => {
      const { dialog } = await open();
      expect(within(dialog).queryByRole("table")).not.toBeInTheDocument();
      expect(within(dialog).queryByRole("columnheader")).not.toBeInTheDocument();
      const item = itemOf(dialog, "claude-sonnet");
      const [first, second] = Array.from(item.children) as HTMLElement[];
      // Line 1: the choice — tick box, name, upstream id, capabilities, context.
      expect(within(first!).getByRole("checkbox")).toBeInTheDocument();
      expect(within(first!).getByText("claude-sonnet")).toBeInTheDocument();
      expect(within(first!).getByText("anthropic/claude-sonnet")).toBeInTheDocument();
      expect(within(first!).getByText("tools")).toBeInTheDocument();
      expect(within(first!).getByText(/Context 200[\s\u00a0,.]000/)).toBeInTheDocument();
      // Line 2: the price, and nothing of line 1.
      expect(within(second!).getByText(/In \$3\.00/)).toBeInTheDocument();
      expect(within(second!).queryByRole("checkbox")).not.toBeInTheDocument();
      expect(item.children).toHaveLength(2);
    });
  });

  describe("discovery of a search backend's engines (Eden AI)", () => {
    const engine = (
      upstream: string,
      perSearch: string | null,
      over: Partial<CatalogueDiscovery["available"][number]> = {},
    ): CatalogueDiscovery["available"][number] => ({
      upstream_model: upstream,
      warnings: [],
      suggested_name: `edenai_search-${upstream}`,
      input_per_mtok: null,
      output_per_mtok: null,
      per_page: null,
      per_minute: null,
      per_mchar: null,
      cache_read_per_mtok: null,
      cache_write_per_mtok: null,
      per_search: perSearch,
      per_image: null,
      per_extra_megapixel: null,
      currency: perSearch === null ? null : "USD",
      context_window: null,
      kind: "search",
      input_modalities: ["text"],
      output_modalities: ["text"],
      supported_features: [],
      blocked_reason: null,
      price_source: perSearch === null ? null : "provider",
      price_lists: [],
      max_input_tokens: null,
      max_output_tokens: null,
      ...over,
    });
    const searchProvider = (id: string, name: string, plugin: string) => ({
      id,
      name,
      description: null,
      base_url: "https://x.test/v3",
      api_key_hint: "",
      has_api_key: true,
      extra_headers: {},
      is_active: true,
      plugin,
      kind: "search",
      model_count: 1,
      created_at: "2026-08-01T10:00:00Z",
      updated_at: "2026-08-01T10:00:00Z",
    });
    const plugin = (name: string, offers: boolean) => ({
      name,
      label: name,
      description: "",
      kind: "search",
      protocol: "openai",
      billing_modes: ["own_prices"],
      default_base_url: "https://x.test/v3",
      base_url_options: [],
      requires_api_key: true,
      self_hosted: false,
      supports_decisions: false,
      offers_search_models: offers,
      is_default: false,
    });
    const open = async (imports: unknown[] = []) => {
      const user = userEvent.setup({ delay: null });
      const base = routes([model()], {}, { bodies: [] }, {
        providers: [
          searchProvider("ps-eden", "edenai_search", "edenai_search"),
          searchProvider("ps-linkup", "linkup", "linkup"),
        ],
      });
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = String(input);
          if (url.includes("/provider-plugins")) {
            // A plain array on the wire, unlike the paged listings.
            return new Response(
              JSON.stringify([plugin("edenai_search", true), plugin("linkup", false)]),
              { headers: { "content-type": "application/json" } },
            );
          }
          if (url.includes("/models/discover")) {
            return jsonResponse({
              ...DISCOVERY,
              provider_model_count: 4,
              available: [
                engine("tavily", "0.008000000000"),
                engine("zai", "0.010000000000"),
                engine("firecrawl", null),
                engine("deepseek", "0.000750000000"),
              ],
            });
          }
          if (url.includes("/models/import") && init?.method === "POST") {
            imports.push(JSON.parse(String(init.body)));
          }
          return base(input, init);
        }),
      );
      renderScreen(<AdminModels />);
      await user.click(screen.getByRole("button", { name: "Discover from providers" }));
      const dialog = await screen.findByRole("dialog");
      return { user, dialog };
    };

    it("offers an engine backend and not a search backend with one model", async () => {
      const { dialog } = await open();
      const options = await within(dialog).findAllByRole("option");
      const names = options.map((option) => option.textContent);
      expect(names).toContain("edenai_search");
      expect(names).not.toContain("linkup");
    });

    it("shows each engine as a search model with its price per request", async () => {
      const { user, dialog } = await open();
      await user.selectOptions(within(dialog).getByLabelText("Provider"), "ps-eden");
      const list = await within(dialog).findByRole("list", { name: /4 search models/i });
      expect(within(dialog).getByRole("heading", { name: "Search models" })).toBeInTheDocument();
      const tavily = within(within(list).getByRole("checkbox", { name: "Import edenai_search-tavily" }).closest("li")!);
      expect(tavily.getByText("Per request $0.008")).toBeInTheDocument();
      expect(
        within(list).getByRole("checkbox", { name: "Import edenai_search-zai" }).closest("li")!,
      ).toHaveTextContent("Per request $0.01");
      expect(within(dialog).queryByText(/nothing that is not already catalogued/)).not.toBeInTheDocument();
      // No rate published for this one: the muted per-request note, not $0.00.
      const unpriced = within(within(list).getByRole("checkbox", { name: "Import edenai_search-firecrawl" }).closest("li")!);
      expect(unpriced.getByText("per request")).toBeInTheDocument();
      expect(unpriced.queryByText(/\$/)).not.toBeInTheDocument();
      // The cheapest engine's real price, not rounded to $0.0008.
      expect(
        within(list).getByRole("checkbox", { name: "Import edenai_search-deepseek" }).closest("li")!,
      ).toHaveTextContent("Per request $0.00075");
    });

    it("imports the ticked engines with no price typed: the provider's is recorded", async () => {
      const imports: { models: { upstream_model: string; manual_price?: unknown }[] }[] = [];
      const { user, dialog } = await open(imports);
      await user.selectOptions(within(dialog).getByLabelText("Provider"), "ps-eden");
      await user.click(await within(dialog).findByRole("checkbox", { name: "Import edenai_search-tavily" }));
      expect(within(dialog).queryAllByRole("textbox", { name: /^(?!Search)/ })).toHaveLength(0);
      await user.click(within(dialog).getByRole("button", { name: /^Import 1/ }));
      await waitFor(() => expect(imports).toHaveLength(1));
      expect(imports[0]!.models).toEqual([{ upstream_model: "tavily" }]);
    });
  });
});
