import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement } from "react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AdminProvider, CatalogueEntry } from "../lib/types";
import { jsonResponse, chooseRowAction } from "../test-helpers";
import { AdminProviders } from "./AdminProviders";

/**
 * The provider screen handles credentials, so the properties worth pinning are
 * about what it does *not* do: never show a key, never send one the operator
 * did not type, and never wipe a stored key as a side effect of editing
 * something else.
 */

function provider(overrides: Partial<AdminProvider> = {}): AdminProvider {
  return {
    id: "pr1",
    name: "acme",
    description: "Commercial API",
    base_url: "https://acme.test/v1",
    api_key_hint: "sk-a…3456",
    has_api_key: true,
    extra_headers: {},
    is_active: true,
    prefix: "",
    plugin: null,
    kind: "provider",
    plugin_kind: "provider",
    billing_mode: "own_prices",
    catalogue_id: null,
    catalogue: null,
    catalogue_missing: false,
    unpriced_model_count: 0,
    out_of_credit_at: null,
    model_count: 3,
    created_at: "2026-08-01T10:00:00Z",
    updated_at: "2026-08-01T10:00:00Z",
    ...overrides,
  };
}

interface Captured {
  bodies: { url: string; body: unknown }[];
}

/**
 * The installed provider types, as the registry would report them.
 *
 * Returned raw rather than through `jsonResponse`, which wraps an array in the
 * pagination envelope every *listing* uses — this endpoint is a handful of
 * installed packages, not a listing, so it answers with a plain array.
 */
const PLUGINS = [
  {
    name: "generic",
    label: "OpenAI-compatible",
    description: "Forwards requests unchanged. Tokens are counted here.",
    kind: "provider",
    billing_modes: ["own_prices"],
    default_base_url: null,
    base_url_options: [],
    is_default: true,
    protocol: "openai",
  },
  {
    name: "openai",
    label: "OpenAI",
    description: "OpenAI's own API.",
    kind: "provider",
    billing_modes: ["own_prices"],
    default_base_url: "https://api.openai.com/v1",
    base_url_options: [],
    is_default: false,
    protocol: "openai",
  },
  {
    name: "vllm",
    label: "vLLM",
    description: "A vLLM server you run yourself.",
    self_hosted: true,
    kind: "provider",
    billing_modes: ["own_prices"],
    default_base_url: null,
    base_url_options: [],
    is_default: false,
    protocol: "openai",
  },
  {
    name: "cortecs",
    label: "Cortecs (router)",
    description: "Chooses a sub-provider per request and reports its own cost.",
    kind: "router",
    billing_modes: ["own_prices", "provider_reported"],
    default_base_url: "https://api.cortecs.ai/v1",
    base_url_options: [],
    is_default: false,
    protocol: "openai",
  },
  {
    name: "anthropic",
    label: "Anthropic (direct)",
    description: "Anthropic's own API.",
    kind: "provider",
    billing_modes: ["own_prices"],
    default_base_url: "https://api.anthropic.com/v1",
    base_url_options: [],
    is_default: false,
    protocol: "anthropic",
  },
  {
    name: "exa",
    label: "Exa (web search)",
    description: "Exa web search.",
    kind: "search",
    billing_modes: ["own_prices"],
    default_base_url: "https://api.exa.ai",
    base_url_options: [],
    is_default: false,
    protocol: "openai",
  },
  {
    name: "jina",
    label: "Jina (web search)",
    description: "Jina web search.",
    kind: "search",
    billing_modes: ["own_prices"],
    default_base_url: "https://s.jina.ai",
    base_url_options: [],
    is_default: false,
    protocol: "openai",
  },
  {
    name: "linkup",
    label: "Linkup (web search)",
    description: "Linkup web search.",
    kind: "search",
    billing_modes: ["own_prices"],
    default_base_url: "https://api.linkup.so/v1",
    base_url_options: [],
    is_default: false,
    protocol: "openai",
  },
  {
    name: "extractor",
    label: "Extractor",
    description: "The deployment's own document extractor.",
    kind: "internal",
    billing_modes: ["own_prices"],
    default_base_url: null,
    base_url_options: [],
    is_default: false,
    protocol: "openai",
  },
];

function entry(overrides: Partial<CatalogueEntry> = {}): CatalogueEntry {
  return {
    base_url_example: null,
    notes: [],
    has_base_layer: true,
    has_console_override: false,
    models: {},
    model_list: null,
    price_file_tag: null,
    models_dev_tag: null,
    thinking_field: null,
    id: "mistral",
    name: "Mistral AI",
    description: null,
    plugin: "openai",
    base_url: "https://api.mistral.test/v1",
    prefix: "mi-",
    region: "eu",
    region_note: null,
    sources: [],
    retention: {
      status: "published",
      zero_data_retention_available: null,
      zero_data_retention: true,
      retention_days: 0,
      trains_on_customer_data: null,
      note: null,
      source_url: null,
    },
    price_hints: [
      {
        model: "m",
        effective_from: "2026-01-01",
        currency: "EUR",
        input_per_mtok: null,
        output_per_mtok: null,
        cache_read_per_mtok: null,
        cache_write_per_mtok: null,
        per_image: null,
        per_page: null,
        per_minute: null,
        per_mchar: null,
      },
    ],
    origins: [
      { field: "name", layer: "builtin", file: "mistral.yaml" },
      { field: "region", layer: "override", file: "mine.yaml" },
    ],
    ...overrides,
  };
}

function routes(
  providers: AdminProvider[],
  captured: Captured = { bodies: [] },
  test?: unknown,
  catalogue: CatalogueEntry[] = [],
) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (init?.body)
      captured.bodies.push({ url, body: JSON.parse(String(init.body)) });

    if (url.includes("/provider-plugins")) {
      return new Response(JSON.stringify(PLUGINS), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }

    if (url.includes("/provider-catalogue")) {
      // A plain array, like the plugins: not a listing.
      return new Response(JSON.stringify(catalogue), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }

    let payload: unknown = [];
    if (url.endsWith("/price-refresh")) {
      payload =
        method === "GET"
          ? {
              applied: 0,
              items: [
                {
                  model_id: "m1",
                  name: "deep-chat",
                  upstream_model: "vendor/deep",
                  status: "changed",
                  current: { input_per_mtok: "1", output_per_mtok: "2", currency: "EUR" },
                  new: { input_per_mtok: "1.5", output_per_mtok: "2", currency: "EUR" },
                },
                {
                  model_id: "m2",
                  name: "same-chat",
                  upstream_model: "vendor/same",
                  status: "unchanged",
                  current: { input_per_mtok: "3", output_per_mtok: "3", currency: "EUR" },
                  new: { input_per_mtok: "3", output_per_mtok: "3", currency: "EUR" },
                },
              ],
            }
          : { applied: 1, items: [] };
    } else if (url.endsWith("/test") && method === "POST") {
      payload = test ?? {
        ok: true,
        status_code: 200,
        detail: "reachable",
        model_count: 4,
        sample: [],
        latency_ms: 42,
      };
    } else if (url.includes("/api/admin/providers")) {
      payload = method === "GET" ? providers : providers[0];
    }
    return jsonResponse(payload);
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

afterEach(() => vi.unstubAllGlobals());

const CORTECS = () =>
  entry({
    id: "cortecs",
    name: "Cortecs",
    plugin: "cortecs",
    base_url: "https://api.cortecs.ai/v1",
    prefix: "",
  });

describe("AdminProviders", () => {
  it("lists a provider with its endpoint", async () => {
    vi.stubGlobal("fetch", routes([provider()]));
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    expect(screen.getByText("https://acme.test/v1")).toBeInTheDocument();
  });

  it("shows only a hint of the key, never the key", async () => {
    vi.stubGlobal("fetch", routes([provider()]));
    renderScreen(<AdminProviders />);

    // The tail on one line; the whole hint is the title, so nothing is lost.
    const tail = await screen.findByText("…3456");
    expect(tail).toHaveAttribute("title", "sk-a…3456");
    expect(screen.queryByText("sk-a…3456")).not.toBeInTheDocument();
  });

  it("says when a provider has no credential", async () => {
    // A local vLLM or Ollama usually needs none, and "none" is different from
    // "we lost it".
    vi.stubGlobal(
      "fetch",
      routes([provider({ has_api_key: false, api_key_hint: "" })]),
    );
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("None")).toBeInTheDocument());
  });

  it("badges a provider that is out of credit, with the time", async () => {
    vi.stubGlobal(
      "fetch",
      routes([
        provider({ out_of_credit_at: "2026-12-14T09:30:00Z" }),
        provider({ id: "pr2", name: "beta" }),
      ]),
    );
    renderScreen(<AdminProviders />);

    const badge = await screen.findByText("Out of credit");
    expect(screen.getAllByText("Out of credit")).toHaveLength(1);
    expect(badge.closest("[title]")?.getAttribute("title")).toMatch(
      /refused requests for a billing reason since/,
    );
  });

  it("marks a provider healthy by hand, and only offers it while marked", async () => {
    const user = userEvent.setup();
    const fetchMock = routes([
      provider({ out_of_credit_at: "2026-12-14T09:30:00Z" }),
    ]);
    vi.stubGlobal("fetch", fetchMock);
    renderScreen(<AdminProviders />);
    await screen.findByText("Out of credit");

    await chooseRowAction(user, "Mark healthy");

    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(
          ([url, init]) =>
            String(url).endsWith("/mark-healthy") && init?.method === "POST",
        ),
      ).toBe(true),
    );
  });

  it("previews a price refresh and applies only the changed models", async () => {
    const user = userEvent.setup();
    const fetchMock = routes([provider()]);
    vi.stubGlobal("fetch", fetchMock);
    renderScreen(<AdminProviders />);
    await screen.findByText("acme");

    await chooseRowAction(user, "Refresh prices");

    // Only the model whose published price differs is listed.
    await screen.findByText("deep-chat");
    expect(screen.queryByText("same-chat")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Refresh 1 price" }));

    await waitFor(() => {
      const call = fetchMock.mock.calls.find(
        ([url, init]) =>
          String(url).endsWith("/price-refresh") && init?.method === "POST",
      );
      expect(call).toBeDefined();
      expect(JSON.parse(String(call?.[1]?.body))).toEqual({
        model_ids: ["m1"],
      });
    });
  });

  it("shows how many models a provider serves", async () => {
    // The blast radius of deactivating or deleting it.
    vi.stubGlobal("fetch", routes([provider()]));
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("3")).toBeInTheDocument());
  });

  it("reports a successful test with what the provider offers", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("fetch", routes([provider()]));
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    await chooseRowAction(user, "Test");

    await waitFor(() =>
      expect(screen.getByText(/4 models/)).toBeInTheDocument(),
    );
  });

  it("shows why a test failed rather than a generic error", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      routes(
        [provider()],
        { bodies: [] },
        {
          ok: false,
          status_code: 401,
          detail: "the provider answered 401 — check the API key",
          model_count: null,
          sample: [],
          latency_ms: 88,
        },
      ),
    );
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    await chooseRowAction(user, "Test");

    await waitFor(() =>
      expect(
        screen.getByText("the provider answered 401 — check the API key"),
      ).toBeInTheDocument(),
    );
  });

  it("does not send an api_key when the field was left alone", async () => {
    // The three-way convention. Editing a base URL must not wipe the stored
    // credential, and sending "" would do exactly that.
    const user = userEvent.setup();
    const captured: Captured = { bodies: [] };
    vi.stubGlobal("fetch", routes([provider()], captured));
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Edit" }));

    const dialog = await screen.findByRole("dialog");
    const url = within(dialog).getByLabelText("Base URL");
    await user.clear(url);
    await user.type(url, "https://acme.test/v2");
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0]?.body as Record<string, unknown>;
    expect(body.base_url).toBe("https://acme.test/v2");
    expect("api_key" in body).toBe(false);
  });

  it("sends an empty api_key only when removal is chosen explicitly", async () => {
    const user = userEvent.setup();
    const captured: Captured = { bodies: [] };
    vi.stubGlobal("fetch", routes([provider()], captured));
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Edit" }));

    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByLabelText("Remove the stored key"));
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    expect((captured.bodies[0]?.body as Record<string, unknown>).api_key).toBe(
      "",
    );
  });

  it("sends a typed key as the replacement", async () => {
    const user = userEvent.setup();
    const captured: Captured = { bodies: [] };
    vi.stubGlobal("fetch", routes([provider()], captured));
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Edit" }));

    const dialog = await screen.findByRole("dialog");
    await user.type(within(dialog).getByLabelText("API key"), "sk-new-999999");
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    expect((captured.bodies[0]?.body as Record<string, unknown>).api_key).toBe(
      "sk-new-999999",
    );
  });

  it("says plainly when nothing is configured", async () => {
    vi.stubGlobal("fetch", routes([]));
    renderScreen(<AdminProviders />);

    await waitFor(() =>
      expect(
        screen.getByText(
          "No providers configured. Nothing can be served until one exists.",
        ),
      ).toBeInTheDocument(),
    );
  });

  it("will not create a provider without a name and endpoint", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("fetch", routes([]));
    renderScreen(<AdminProviders />);

    await user.click(screen.getByRole("button", { name: "Add provider" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("button", { name: "Add" })).toBeDisabled();

    await user.type(within(dialog).getByLabelText("Name"), "ollama");
    await user.type(
      within(dialog).getByLabelText("Base URL"),
      "http://ollama:11434/v1",
    );
    expect(within(dialog).getByRole("button", { name: "Add" })).toBeEnabled();
  });
});

describe("AdminProviders: the prefix preview", () => {
  it("shows the model name the prefix produces, with no separator added", async () => {
    // P42: the prefix is used exactly as typed, so "whisper" and an upstream id
    // run together. The preview is what lets the operator see that before
    // saving, and the hint says how to separate.
    const user = userEvent.setup();
    vi.stubGlobal("fetch", routes([]));
    renderScreen(<AdminProviders />);

    await user.click(screen.getByRole("button", { name: "Add provider" }));
    const dialog = await screen.findByRole("dialog");
    const preview = within(dialog).getByTestId("prefix-preview");
    expect(preview).toHaveTextContent("becomes faster-whisper-small");

    await user.type(within(dialog).getByLabelText("Model name prefix"), "whisper");
    expect(preview).toHaveTextContent("becomes whisperfaster-whisper-small");
    expect(preview).not.toHaveTextContent("whisper-faster-whisper-small");

    // An explicit separator is respected exactly.
    await user.type(within(dialog).getByLabelText("Model name prefix"), "-");
    expect(preview).toHaveTextContent("becomes whisper-faster-whisper-small");

    expect(
      within(dialog).getByText(/Used as typed; end it with - or \/ to separate\./),
    ).toBeInTheDocument();
  });
});

describe("AdminProviders: choosing a type", () => {
  it("offers catalogue entries, then one generic option per protocol", async () => {
    // Type is the protocol: vendor plugins (OpenAI, Cortecs) are not types and
    // search/plumbing plugins are not offered at all. Anthropic's generic option
    // appears only when its plugin is installed.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      routes([provider()], undefined, undefined, [CORTECS()]),
    );
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.queryByLabelText("Type")).not.toBeInTheDocument();
    expect(dialog.queryByLabelText("Catalogue entry")).not.toBeInTheDocument();
    const select = dialog.getByLabelText("Provider");
    const names = within(select)
      .getAllByRole("option")
      .map((option) => option.textContent);
    expect(names).toEqual([
      "Cortecs",
      "OpenAI-compatible (generic)",
      "Anthropic (generic)",
    ]);
    expect(select).toHaveValue("g:openai");
  });

  it("keeps the row's own type selectable when editing past the filter", async () => {
    // The extractor row is managed here but its kind is not offered on
    // create: opening it must not blank its Type.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      routes([
        provider({
          id: "px",
          name: "extract",
          plugin: "extractor",
          kind: "internal",
          plugin_kind: "internal",
        }),
      ]),
    );
    renderScreen(<AdminProviders />);

    await waitFor(() =>
      expect(screen.getByText("extract")).toBeInTheDocument(),
    );
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = within(await screen.findByRole("dialog"));
    const type = dialog.getByLabelText("Type") as HTMLSelectElement;
    const names = [...type.options].map((option) => option.text);
    expect(names.some((text) => /Extractor/.test(text))).toBe(true);
    expect(type.value).toBe("extractor");
  });

  it("explains what the chosen type means for billing", async () => {
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal("fetch", routes([provider()]));
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText(/Tokens are counted here/)).toBeInTheDocument();
  });

  it("puts the servers you run first, apart from the hosted services", async () => {
    // The generic type asks a price for every imported model; the self-hosted
    // types do not. They must be findable where the type is chosen.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      routes([provider()], undefined, undefined, [
        CORTECS(),
        entry({
          id: "vllm",
          name: "vLLM",
          plugin: "vllm",
          base_url: null,
          prefix: "",
        }),
      ]),
    );
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    const groups = [
      ...dialog.getByLabelText("Provider").querySelectorAll("optgroup"),
    ];
    expect(groups.map((group) => group.label)).toEqual([
      "Your own server (no price list)",
      "Hosted services",
    ]);
    expect([...groups[0]!.querySelectorAll("option")].map((o) => o.text)).toEqual([
      "vLLM",
    ]);
    const hosted = [...groups[1]!.querySelectorAll("option")].map((o) => o.text);
    expect(hosted).toContain("Cortecs");
    expect(hosted).toContain("OpenAI-compatible (generic)");
    expect(hosted).not.toContain("vLLM");
    // The generic type says where a server of your own belongs.
    expect(dialog.getByText(/choose vLLM, SGLang, llama\.cpp or Kokoro/)).toBeInTheDocument();
  });

  it("lists entries that come only from the operator's files first", async () => {
    const user = userEvent.setup({ delay: null });
    const added: CatalogueEntry["origins"] = [{ field: "name", layer: "override", file: "mine.yaml" }];
    vi.stubGlobal(
      "fetch",
      routes([], undefined, undefined, [
        // An override of a built-in entry has mixed origins and stays put.
        CORTECS(),
        entry({ id: "ollama-cloud", name: "Ollama Cloud", plugin: "generic", origins: added }),
        entry({ id: "lab", name: "Lab server", plugin: "vllm", origins: added }),
      ]),
    );
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByRole("option", { name: "Lab server" });
    const groups = [
      ...dialog.getByLabelText("Provider").querySelectorAll("optgroup"),
    ];
    expect(groups.map((group) => group.label)).toEqual([
      "From your files",
      "Hosted services",
    ]);
    expect([...groups[0]!.querySelectorAll("option")].map((o) => o.text)).toEqual([
      "Ollama Cloud",
      "Lab server",
    ]);
    expect(dialog.getAllByRole("option", { name: "Lab server" })).toHaveLength(1);
    expect(dialog.getByRole("option", { name: "Cortecs" })).toBeInTheDocument();
  });

  it("links the how-to for a provider file from both generic types", async () => {
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal("fetch", routes([], undefined, undefined, [CORTECS()]));
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    const select = await dialog.findByLabelText("Provider");
    await dialog.findByRole("option", { name: "Anthropic (generic)" });
    for (const value of ["g:openai", "g:anthropic"]) {
      await user.selectOptions(select, value);
      expect(dialog.getByRole("link", { name: "Add it with a file" })).toHaveAttribute(
        "href",
        "https://paoloviviani.github.io/Pystino/add-provider-file/",
      );
    }
    await user.selectOptions(select, "c:cortecs");
    expect(dialog.queryByRole("link", { name: "Add it with a file" })).not.toBeInTheDocument();
  });

  it("only offers pass-through billing for a type that can support it", async () => {
    // The generic type reads no authoritative figure, so offering the choice
    // would be offering a configuration the API refuses.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      routes([provider()], undefined, undefined, [CORTECS()]),
    );
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.queryByLabelText("Billing")).not.toBeInTheDocument();

    await user.selectOptions(dialog.getByLabelText("Provider"), "c:cortecs");
    expect(dialog.getByLabelText("Billing")).toBeInTheDocument();
  });

  it("warns that pass-through still needs prices", async () => {
    // Admission happens before the request; the provider's figure arrives
    // after. An unpriced model reserves nothing and no ceiling ever trips.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      routes([provider()], undefined, undefined, [CORTECS()]),
    );
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    await user.selectOptions(dialog.getByLabelText("Provider"), "c:cortecs");
    await user.selectOptions(
      dialog.getByLabelText("Billing"),
      "provider_reported",
    );

    expect(dialog.getByText(/Prices are still needed/)).toBeInTheDocument();
  });

  it("sends the kind implied by the entry's plugin, not one the operator typed", async () => {
    // Whether the serving endpoint is chosen per request is a property of the
    // counterparty, not an opinion an operator should have to hold.
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [] };
    vi.stubGlobal(
      "fetch",
      routes([provider()], captured, undefined, [CORTECS()]),
    );
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    await user.selectOptions(dialog.getByLabelText("Provider"), "c:cortecs");
    await user.click(dialog.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies.at(-1)!.body as Record<string, unknown>;
    expect(body.plugin).toBe("cortecs");
    expect(body.kind).toBe("router");
  });

  it("fills the endpoint in from the type, so Anthropic is a name and a key", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [] };
    vi.stubGlobal("fetch", routes([provider()], captured));
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    await user.type(dialog.getByLabelText("Name"), "claude");
    await user.selectOptions(dialog.getByLabelText("Provider"), "g:anthropic");

    const url = dialog.getByLabelText("Base URL") as HTMLInputElement;
    expect(url.value).toBe("https://api.anthropic.com/v1");

    // The dialog can be submitted without typing the endpoint at all: the
    // field was filled by the type, and the API would apply the same default
    // if it were cleared.
    await user.click(dialog.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies.at(-1)!.body as Record<string, unknown>;
    expect(body.base_url).toBe("https://api.anthropic.com/v1");
    expect(body.plugin).toBe("anthropic");
  });

  it("does not clobber an endpoint the operator typed themselves", async () => {
    // A URL that is not some plugin's default is the operator's own — a
    // private gateway, a proxy — and choosing a type afterwards must leave it.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal("fetch", routes([provider()]));
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    await user.type(
      dialog.getByLabelText("Base URL"),
      "https://claude.internal.test/v1",
    );
    await user.selectOptions(dialog.getByLabelText("Provider"), "g:anthropic");

    expect((dialog.getByLabelText("Base URL") as HTMLInputElement).value).toBe(
      "https://claude.internal.test/v1",
    );
  });

  it("shows what each provider is, and flags what needs attention", async () => {
    vi.stubGlobal(
      "fetch",
      routes([
        provider({
          plugin: "cortecs",
          kind: "router",
          plugin_kind: "router",
          billing_mode: "provider_reported",
          unpriced_model_count: 2,
          out_of_credit_at: null,
        }),
      ]),
    );
    renderScreen(<AdminProviders />);

    const table = within(await screen.findByRole("table"));
    // The *label*, not the plugin's internal name. Waiting on the label is also
    // what makes this deterministic: until the type list arrives the cell falls
    // back to the raw name, so asserting "cortecs" was asserting a state that
    // exists only before the query settles.
    await waitFor(() =>
      expect(table.getByText("Cortecs (router)")).toBeInTheDocument(),
    );
    expect(table.getByText("Router")).toBeInTheDocument();
    expect(table.getByText("Bills from provider")).toBeInTheDocument();
    expect(table.getByText("2 unpriced")).toBeInTheDocument();
  });

  it("flags a plugin whose kind disagrees with the stored one", async () => {
    // Naming the router plugin while the row still says `provider` is a
    // configuration to point at rather than a silent inconsistency.
    vi.stubGlobal(
      "fetch",
      routes([
        provider({
          plugin: "cortecs",
          kind: "provider",
          plugin_kind: "router",
        }),
      ]),
    );
    renderScreen(<AdminProviders />);

    const table = within(await screen.findByRole("table"));
    await waitFor(() =>
      expect(table.getByText("Kind mismatch")).toBeInTheDocument(),
    );
  });
});

describe("AdminProviders: the local extractor cannot be deleted", () => {
  it("disables Delete for an internal-kind provider", async () => {
    // The gateway answers 409 either way (`routers/admin.py`); disabling the
    // button here means an administrator sees that up front rather than
    // after a click and an error toast.
    vi.stubGlobal(
      "fetch",
      routes([
        provider({
          name: "extractor",
          plugin: "extractor",
          kind: "internal",
          plugin_kind: "internal",
        }),
      ]),
    );
    renderScreen(<AdminProviders />);

    const table = within(await screen.findByRole("table"));
    await waitFor(() =>
      expect(table.getByText("extractor")).toBeInTheDocument(),
    );
    await userEvent
      .setup()
      .click(table.getByRole("button", { name: /^Actions for / }));
    const del = await screen.findByRole("menuitem", { name: "Delete" });
    expect(del).toHaveAttribute("aria-disabled", "true");
    expect(del).toHaveAttribute(
      "title",
      "The built-in reader can't be removed; deactivate it or limit who may use it instead.",
    );
  });

  it("leaves Delete enabled for an ordinary provider", async () => {
    vi.stubGlobal("fetch", routes([provider()]));
    renderScreen(<AdminProviders />);

    const table = within(await screen.findByRole("table"));
    await waitFor(() => expect(table.getByText("acme")).toBeInTheDocument());
    await userEvent
      .setup()
      .click(table.getByRole("button", { name: /^Actions for / }));
    expect(
      await screen.findByRole("menuitem", { name: "Delete" }),
    ).not.toHaveAttribute("aria-disabled", "true");
  });

  it("still offers Deactivate for the internal provider", async () => {
    vi.stubGlobal(
      "fetch",
      routes([
        provider({
          name: "extractor",
          plugin: "extractor",
          kind: "internal",
          plugin_kind: "internal",
        }),
      ]),
    );
    renderScreen(<AdminProviders />);

    const table = within(await screen.findByRole("table"));
    await waitFor(() =>
      expect(table.getByText("extractor")).toBeInTheDocument(),
    );
    await userEvent
      .setup()
      .click(table.getByRole("button", { name: /^Actions for / }));
    expect(
      await screen.findByRole("menuitem", { name: "Deactivate" }),
    ).not.toHaveAttribute("aria-disabled", "true");
  });

  it("flags a provider whose endpoint differs from its catalogue entry and updates it on click", async () => {
    const captured: { bodies: { url: string; body: unknown }[] } = {
      bodies: [],
    };
    vi.stubGlobal(
      "fetch",
      routes(
        [
          provider({
            catalogue_id: "mistral",
            base_url: "https://api.old.test/v1",
            catalogue: entry({ base_url: "https://api.mistral.test/v1" }),
          }),
        ],
        captured,
      ),
    );
    renderScreen(<AdminProviders />);

    expect(
      await screen.findByText("Catalogue endpoint differs"),
    ).toBeInTheDocument();
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Use catalogue endpoint" }));
    await waitFor(() => expect(captured.bodies.length).toBe(1));
    expect(captured.bodies[0]?.body).toEqual({
      base_url: "https://api.mistral.test/v1",
    });
  });

  it("does not flag a provider on the catalogue's endpoint, nor an unlinked one", async () => {
    vi.stubGlobal(
      "fetch",
      routes(
        [
          provider({
            catalogue_id: "mistral",
            base_url: "https://api.mistral.test/v1",
            catalogue: entry({ base_url: "https://api.mistral.test/v1/" }),
          }),
          provider({
            id: "p2",
            name: "by hand",
            base_url: "https://x.test/v1",
          }),
        ],
        { bodies: [] },
      ),
    );
    renderScreen(<AdminProviders />);
    await screen.findByText("by hand");
    expect(
      screen.queryByText("Catalogue endpoint differs"),
    ).not.toBeInTheDocument();
  });

  it("badges a provider with its region and zero retention, and flags a lost entry", async () => {
    vi.stubGlobal(
      "fetch",
      routes(
        [
          provider({ catalogue_id: "mistral", catalogue: entry() }),
          provider({
            id: "pr2",
            name: "gone",
            catalogue_id: "old",
            catalogue_missing: true,
          }),
        ],
        { bodies: [] },
        undefined,
        [entry()],
      ),
    );
    renderScreen(<AdminProviders />);

    await waitFor(() =>
      expect(screen.getByText("Region eu")).toBeInTheDocument(),
    );
    expect(screen.getAllByText("Zero data retention").length).toBeGreaterThan(
      0,
    );
    expect(screen.getByText("Catalogue entry missing")).toBeInTheDocument();
  });

  it("a self-hosted entry shows its own address as an example and its server notes", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      routes([], { bodies: [] }, undefined, [
        entry({
          id: "vllm",
          name: "vLLM",
          plugin: "vllm",
          base_url: null,
          base_url_example: "http://host:8000/v1",
          notes: ["Tools: start the server with --enable-auto-tool-choice."],
        }),
      ]),
    );
    renderScreen(<AdminProviders />);
    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = await screen.findByRole("dialog");
    await user.selectOptions(
      await within(dialog).findByLabelText("Provider"),
      "c:vllm",
    );
    const url = within(dialog).getByLabelText("Base URL");
    // Nothing is pre-filled: the address is the administrator's own.
    expect(url).toHaveValue("");
    expect(url).toHaveAttribute("placeholder", "http://host:8000/v1");
    expect(
      within(dialog).getByText(/--enable-auto-tool-choice/),
    ).toBeInTheDocument();
  });

  it("creating from an entry pre-fills the form and sends the link", async () => {
    const user = userEvent.setup();
    const captured: Captured = { bodies: [] };
    vi.stubGlobal("fetch", routes([], captured, undefined, [entry()]));
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = await screen.findByRole("dialog");
    await user.selectOptions(
      await within(dialog).findByLabelText("Provider"),
      "c:mistral",
    );

    expect(within(dialog).getByLabelText("Base URL")).toHaveValue(
      "https://api.mistral.test/v1",
    );
    expect(within(dialog).getByLabelText("Model name prefix")).toHaveValue(
      "mi-",
    );
    expect(within(dialog).getByLabelText("Name")).toHaveValue("mistral");
    await user.click(within(dialog).getByRole("button", { name: "Add" }));

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0]?.body as Record<string, unknown>;
    expect(body.catalogue_id).toBe("mistral");
    expect(body.plugin).toBe("openai");
  });

  it("editing something else does not rewrite the catalogue link", async () => {
    const user = userEvent.setup();
    const captured: Captured = { bodies: [] };
    vi.stubGlobal(
      "fetch",
      routes(
        [provider({ catalogue_id: "mistral", catalogue: entry() })],
        captured,
        undefined,
        [entry()],
      ),
    );
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = await screen.findByRole("dialog");
    await user.type(within(dialog).getByLabelText("Description"), "!");
    await user.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    expect("catalogue_id" in (captured.bodies[0]?.body as object)).toBe(false);
  });

  it("choosing an entry sends its link and plugin; a generic option sends the plugin and no link", async () => {
    const user = userEvent.setup();
    const captured: Captured = { bodies: [] };
    vi.stubGlobal("fetch", routes([], captured, undefined, [CORTECS()]));
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    const select = await dialog.findByLabelText("Provider");
    await user.selectOptions(select, "c:cortecs");
    expect(
      dialog.getByText(
        "OpenAI-compatible, with Cortecs (router) customisations",
      ),
    ).toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(captured.bodies.length).toBe(1));
    let body = captured.bodies[0]?.body as Record<string, unknown>;
    expect(body.plugin).toBe("cortecs");
    expect(body.catalogue_id).toBe("cortecs");

    // Back to a generic option: the link goes. The URL was the previous
    // plugin's own default, so it follows the new type (an operator's own URL
    // is covered by "does not clobber an endpoint the operator typed").
    await user.selectOptions(select, "g:anthropic");
    expect(dialog.getByLabelText("Base URL")).toHaveValue(
      "https://api.anthropic.com/v1",
    );
    await user.click(dialog.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(captured.bodies.length).toBe(2));
    body = captured.bodies[1]?.body as Record<string, unknown>;
    expect(body.plugin).toBe("anthropic");
    expect("catalogue_id" in body).toBe(false);

    await user.selectOptions(select, "g:openai");
    await user.click(dialog.getByRole("button", { name: "Add" }));
    await waitFor(() => expect(captured.bodies.length).toBe(3));
    body = captured.bodies[2]?.body as Record<string, unknown>;
    expect(body.plugin).toBeNull();
    expect("catalogue_id" in body).toBe(false);
  });

  it("shows the Anthropic protocol for an Anthropic entry", async () => {
    const user = userEvent.setup();
    const anthropic = entry({
      id: "anthropic",
      name: "Anthropic",
      plugin: "anthropic",
      base_url: "https://api.anthropic.com/v1",
      prefix: "",
    });
    vi.stubGlobal("fetch", routes([], undefined, undefined, [anthropic]));
    renderScreen(<AdminProviders />);

    await user.click(
      await screen.findByRole("button", { name: "Add provider" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    await user.selectOptions(
      await dialog.findByLabelText("Provider"),
      "c:anthropic",
    );
    expect(
      dialog.getByText("Anthropic", { selector: "p, span, div" }),
    ).toBeInTheDocument();
    expect(dialog.queryByText(/customisations/)).not.toBeInTheDocument();
  });

  it("preselects the row's entry on edit, and does not rewrite the link", async () => {
    const user = userEvent.setup();
    const captured: Captured = { bodies: [] };
    // Old row: its plugin (cortecs) disagrees with the entry's (openai).
    vi.stubGlobal(
      "fetch",
      routes(
        [
          provider({
            plugin: "cortecs",
            kind: "router",
            catalogue_id: "mistral",
            catalogue: entry(),
          }),
        ],
        captured,
        undefined,
        [entry(), CORTECS()],
      ),
    );
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByLabelText("Provider")).toHaveValue("c:mistral");
    await user.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0]?.body as Record<string, unknown>;
    expect(body.plugin).toBe("cortecs"); // the stored plugin is not silently changed
    expect("catalogue_id" in body).toBe(false);
  });

  it("preselects the matching generic option for rows without an entry", async () => {
    const user = userEvent.setup();
    vi.stubGlobal(
      "fetch",
      routes([provider({ plugin: "anthropic" })], undefined, undefined, [
        entry(),
      ]),
    );
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByLabelText("Provider")).toHaveValue("g:anthropic");
  });

  it("preselects the one entry matching a legacy vendor plugin, without writing the link", async () => {
    const user = userEvent.setup();
    const captured: Captured = { bodies: [] };
    vi.stubGlobal(
      "fetch",
      routes(
        [provider({ plugin: "cortecs", kind: "router" })],
        captured,
        undefined,
        [CORTECS()],
      ),
    );
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByLabelText("Provider")).toHaveValue("c:cortecs");
    // Billing still follows the plugin.
    expect(dialog.getByLabelText("Billing")).toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0]?.body as Record<string, unknown>;
    expect(body.plugin).toBe("cortecs");
    expect("catalogue_id" in body).toBe(false);
  });

  it("shows a disabled legacy option for a vendor plugin with no single matching entry", async () => {
    const user = userEvent.setup();
    const captured: Captured = { bodies: [] };
    vi.stubGlobal(
      "fetch",
      routes([provider({ plugin: "cortecs", kind: "router" })], captured),
    );
    renderScreen(<AdminProviders />);

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = within(await screen.findByRole("dialog"));
    const select = dialog.getByLabelText("Provider");
    expect(select).toHaveValue("legacy");
    const option = within(select).getByRole("option", {
      name: "Cortecs (router) (legacy, OpenAI-compatible)",
    });
    expect(option).toBeDisabled();
    await user.click(dialog.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    expect((captured.bodies[0]?.body as Record<string, unknown>).plugin).toBe(
      "cortecs",
    );
  });
});
