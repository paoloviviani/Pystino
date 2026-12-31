import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AdminModel, Price } from "../lib/types";
import { jsonResponse } from "../test-helpers";
import { AdminModelDetail, parseSizeRates } from "./AdminModelDetail";

/**
 * The model page: what a model is, what it costs, and who may spend it.
 *
 * Pricing was a screen of its own until this page absorbed it, so the
 * properties worth pinning are the ones that crossed the seam — a price is
 * appended and never edited, cache rates can be set at all, and an unpriced
 * model says so *here*, where someone is already looking at the model.
 *
 * The capability tests came from AdminModels.test.tsx with the editor itself.
 * They are the same properties, checked in the same order; only the way in
 * changed, from a dialog on the listing to the page.
 */

function price(overrides: Partial<Price> = {}): Price {
  return {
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
    ...overrides,
  };
}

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
    current_price: price(),
    input_modalities: ["text"],
    output_modalities: ["text"],
    supported_features: [],
    granted_to: ["research"],
    granted_to_users: [],
    aliases_pointing_here: [],
    ...overrides,
  };
}

interface Captured {
  bodies: unknown[];
  prices: unknown[];
}

function routes(
  subject: AdminModel,
  history: Price[] = [price()],
  captured: Captured = { bodies: [], prices: [] },
) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";

    if (method === "PATCH") {
      captured.bodies.push(JSON.parse(String(init?.body)));
      return jsonResponse(subject);
    }
    // Before the bare model route: the price path contains it.
    if (url.includes("/prices")) {
      if (method === "POST") {
        captured.prices.push(JSON.parse(String(init?.body)));
        return jsonResponse(price(), 201);
      }
      return jsonResponse(history);
    }
    if (url.includes("/api/admin/groups")) {
      return jsonResponse([
        {
          id: "g1",
          name: "research",
          description: null,
          source: "idp",
          is_active: true,
          member_count: 2,
          models: ["fast-summariser"],
        },
        {
          id: "g2",
          name: "teaching",
          description: null,
          source: "idp",
          is_active: true,
          member_count: 5,
          models: [],
        },
      ]);
    }
    if (url.includes("/api/admin/users")) return jsonResponse([]);
    if (url.includes("/api/admin/models/")) return jsonResponse(subject);
    return jsonResponse([]);
  });
}

function renderScreen() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/admin/models/m1"]}>
        <Routes>
          <Route path="/admin/models/:modelId" element={<AdminModelDetail />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => vi.unstubAllGlobals());

/**
 * One capability set, addressed by its legend.
 *
 * Scoping is not tidiness here: "Accepts" and "Produces" both offer a box
 * called `image`, so an unscoped query is ambiguous — which is precisely the
 * confusion the legend exists to resolve for anyone reading the form aloud.
 */
function group(name: string) {
  return within(screen.getByRole("group", { name }));
}

/** The page has loaded the model when its name is the heading. */
async function ready() {
  await waitFor(() =>
    expect(
      screen.getByRole("heading", { name: "fast-summariser" }),
    ).toBeInTheDocument(),
  );
}

async function save(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Save changes" }));
}

describe("AdminModelDetail", () => {
  it("probes a self-hosted server, shows its warning, and fills only what the admin then saves", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    const base = routes(
      model({
        provider_self_hosted: true,
        context_window: null,
        supported_features: [],
      }),
      [price()],
      captured,
    );
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).includes("/probe")
        ? Promise.resolve(
            jsonResponse({
              server: "vLLM 0.10.1",
              warnings: [
                "The server refused a tool request. Start it with --enable-auto-tool-choice --tool-call-parser <parser> to use tools.",
              ],
              tools: false,
              reasoning: null,
              reported_context_window: 32768,
              proposal: {
                context_window: 32768,
                max_output_tokens: null,
                max_input_tokens: null,
                default_reasoning_effort: null,
                reasoning_efforts: [],
                add_features: [],
                input_modalities: ["text"],
              },
            }),
          )
        : base(input, init),
    );
    renderScreen();
    await ready();

    await user.click(screen.getByRole("button", { name: "Check the server" }));
    expect(await screen.findByText(/--tool-call-parser/)).toBeInTheDocument();
    expect(screen.getByText(/parser is missing/)).toBeInTheDocument();

    // Nothing is written by the probe itself.
    expect(captured.bodies).toHaveLength(0);
    await user.click(
      screen.getByRole("button", {
        name: "Fill the form with what is missing",
      }),
    );
    await user.selectOptions(
      screen.getByLabelText("Default reasoning effort"),
      "high",
    );
    await save(user);
    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0] as Record<string, unknown>;
    expect(body.context_window).toBe(32768);
    expect(body.default_reasoning_effort).toBe("high");
  });

  it("re-syncs a model from another Pystino and fills what changed upstream", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    const base = routes(
      model({
        provider_syncs_metadata: true,
        context_window: 32000,
        supported_features: ["tools"],
      }),
      [price()],
      captured,
    );
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).includes("/probe")
        ? Promise.resolve(
            jsonResponse({
              server: "Pystino",
              warnings: [],
              tools: null,
              reasoning: null,
              reported_context_window: 200000,
              proposal: {
                context_window: 200000,
                max_output_tokens: 32000,
                max_input_tokens: null,
                default_reasoning_effort: null,
                reasoning_efforts: [],
                add_features: ["reasoning"],
                input_modalities: [],
              },
            }),
          )
        : base(input, init),
    );
    renderScreen();
    await ready();

    await user.click(
      screen.getByRole("button", { name: "Update from the other gateway" }),
    );
    // The self-hosted tool-support line does not apply to another gateway.
    expect(await screen.findByText(/200000 tokens/)).toBeInTheDocument();
    expect(screen.queryByText(/Tool support could not/)).toBeNull();
    await user.click(
      screen.getByRole("button", { name: "Fill the form with what changed" }),
    );
    await save(user);
    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0] as Record<string, unknown>;
    expect(body.context_window).toBe(200000);
    expect(body.max_output_tokens).toBe(32000);
  });

  it("saves the declared reasoning efforts, and null when blank", async () => {
    const user = userEvent.setup();
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal(
      "fetch",
      routes(
        model({ reasoning_efforts: ["low", "high"] }),
        [price()],
        captured,
      ),
    );
    renderScreen();
    await ready();
    const field = screen.getByLabelText("Reasoning efforts the model accepts");
    expect(field).toHaveValue("low, high");
    await user.clear(field);
    await user.type(field, "off, Low high,xhigh");
    await save(user);
    await waitFor(() => expect(captured.bodies.length).toBe(1));
    expect(
      (captured.bodies[0] as Record<string, unknown>).reasoning_efforts,
    ).toEqual(["off", "low", "high", "xhigh"]);
    await user.clear(field);
    await save(user);
    await waitFor(() => expect(captured.bodies.length).toBe(2));
    expect(
      (captured.bodies[1] as Record<string, unknown>).reasoning_efforts,
    ).toBeNull();
  });

  it("offers no server probe for a hosted provider", async () => {
    vi.stubGlobal("fetch", routes(model()));
    renderScreen();
    await ready();
    expect(
      screen.queryByRole("button", { name: "Check the server" }),
    ).not.toBeInTheDocument();
  });

  it.each([false, true])(
    "toggles Public from the access section (public: %s)",
    async (isPublic) => {
      const user = userEvent.setup({ delay: null });
      const captured: Captured = { bodies: [], prices: [] };
      vi.stubGlobal(
        "fetch",
        routes(model({ is_public: isPublic }), [price()], captured),
      );
      renderScreen();
      await ready();

      const box = screen.getByRole("checkbox", { name: "Public" });
      expect((box as HTMLInputElement).checked).toBe(isPublic);
      expect(box).toHaveAccessibleDescription(
        "Every user can use it, without a grant.",
      );
      expect(screen.queryByText("Visibility")).toBeNull();
      await user.click(box);

      await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
      expect(captured.bodies[0]).toEqual({ is_public: !isPublic });
      // Groups stay editable whether or not the model is public.
      expect(
        screen.getByRole("checkbox", { name: "research" }),
      ).toBeEnabled();
    },
  );

  it("sends an edited display name to the API", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal(
      "fetch",
      routes(model({ display_name: null }), [price()], captured),
    );
    renderScreen();
    await ready();

    const field = screen.getByLabelText("Display name");
    await user.clear(field);
    await user.type(field, "Fast summariser");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0] as Record<string, unknown>;
    expect(body.display_name).toBe("Fast summariser");
  });

  it("clears a display name by emptying the box and saving", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal(
      "fetch",
      routes(model({ display_name: "Fast summariser" }), [price()], captured),
    );
    renderScreen();
    await ready();

    await user.clear(screen.getByLabelText("Display name"));
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0] as Record<string, unknown>;
    expect(body.display_name).toBeNull();
  });

  it("ticks audio in and text out when the kind becomes transcription", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal("fetch", routes(model(), [price()], captured));
    renderScreen();
    await ready();

    await user.selectOptions(screen.getByLabelText("Kind"), "transcription");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0] as Record<string, unknown>;
    expect(body.kind).toBe("transcription");
    expect(body.input_modalities).toEqual(["audio"]);
    expect(body.output_modalities).toEqual(["text"]);
  });

  it("shows the display name callers are given, and which name they send", async () => {
    vi.stubGlobal("fetch", routes(model({ display_name: "Fast summariser" })));
    renderScreen();
    await ready();

    // Both, because they answer different questions: the id is what a request
    // must carry, the display name is what a picker shows.
    expect(screen.getByLabelText("Display name")).toHaveValue(
      "Fast summariser",
    );
    expect(
      screen.getByText("fast-summariser", { selector: "code" }),
    ).toBeInTheDocument();
  });

  it("sends an edited capability set to the API", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal(
      "fetch",
      routes(model({ supported_features: ["tools"] }), [price()], captured),
    );
    renderScreen();
    await ready();
    await user.click(
      group("Features").getByRole("checkbox", { name: /^reasoning/ }),
    );
    await save(user);

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0] as Record<string, unknown>;
    expect(body.supported_features).toEqual(["tools", "reasoning"]);
  });

  it("shows what the model already claims as ticked", async () => {
    vi.stubGlobal(
      "fetch",
      routes(
        model({
          input_modalities: ["text", "image"],
          supported_features: ["tools"],
        }),
      ),
    );
    renderScreen();
    await ready();

    expect(
      group("Accepts").getByRole("checkbox", { name: /^image/ }),
    ).toBeChecked();
    expect(
      group("Accepts").getByRole("checkbox", { name: /^audio/ }),
    ).not.toBeChecked();
    expect(
      group("Features").getByRole("checkbox", { name: /^tools/ }),
    ).toBeChecked();
    expect(
      group("Features").getByRole("checkbox", { name: /^reasoning/ }),
    ).not.toBeChecked();
  });

  describe("Images in tool results", () => {
    const box = () =>
      group("Features").getByRole("checkbox", {
        name: /^Images in tool results/,
      });

    it("is offered, ticked, for a model that accepts images", async () => {
      vi.stubGlobal(
        "fetch",
        routes(
          model({
            input_modalities: ["text", "image"],
            supported_features: ["tool_images", "tools"],
          }),
        ),
      );
      renderScreen();
      await ready();

      expect(box()).toBeEnabled();
      expect(box()).toBeChecked();
      // A named option with its help line, not the raw value, and not in Other.
      expect(
        screen.getByText(
          /may show it images returned by tools/,
        ),
      ).toBeVisible();
      expect(screen.getByLabelText("Other features")).toHaveValue("");
    });

    it("is disabled for a model that does not accept images", async () => {
      vi.stubGlobal("fetch", routes(model({ input_modalities: ["text"] })));
      renderScreen();
      await ready();

      expect(box()).toBeDisabled();
      expect(box()).not.toBeChecked();
    });

    it("sends the change when it is turned off", async () => {
      const user = userEvent.setup({ delay: null });
      const captured: Captured = { bodies: [], prices: [] };
      vi.stubGlobal(
        "fetch",
        routes(
          model({
            input_modalities: ["text", "image"],
            supported_features: ["tool_images", "tools"],
          }),
          [price()],
          captured,
        ),
      );
      renderScreen();
      await ready();
      await user.click(box());
      await save(user);

      await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
      const body = captured.bodies[0] as Record<string, unknown>;
      expect(body.supported_features).toEqual(["tools"]);
    });

    it("is dropped from the update when image input is unticked", async () => {
      const user = userEvent.setup({ delay: null });
      const captured: Captured = { bodies: [], prices: [] };
      vi.stubGlobal(
        "fetch",
        routes(
          model({
            input_modalities: ["text", "image"],
            supported_features: ["tool_images", "tools"],
          }),
          [price()],
          captured,
        ),
      );
      renderScreen();
      await ready();
      await user.click(
        group("Accepts").getByRole("checkbox", { name: /^image/ }),
      );
      expect(box()).toBeDisabled();
      await save(user);

      await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
      expect(
        (captured.bodies[0] as Record<string, unknown>).supported_features,
      ).toEqual(["tools"]);
    });
  });

  it("unticking a box takes the capability away", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal(
      "fetch",
      routes(
        model({ supported_features: ["tools", "reasoning"] }),
        [price()],
        captured,
      ),
    );
    renderScreen();
    await ready();
    await user.click(
      group("Features").getByRole("checkbox", { name: /^tools/ }),
    );
    await save(user);

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    expect(
      (captured.bodies[0] as Record<string, unknown>).supported_features,
    ).toEqual(["reasoning"]);
  });

  it("keeps a capability the provider invented that has no checkbox", async () => {
    // The failure this whole design exists to prevent (ADR 0031). A value with
    // nowhere to render would be dropped by the first save, so an operator
    // would destroy information by opening the page and clicking Save without
    // touching anything.
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal(
      "fetch",
      routes(
        model({ supported_features: ["tools", "web_search"] }),
        [price()],
        captured,
      ),
    );
    renderScreen();
    await ready();
    // Visible and editable, not merely retained behind the scenes.
    expect(group("Features").getByLabelText("Other features")).toHaveValue(
      "web_search",
    );

    await user.click(
      group("Features").getByRole("checkbox", { name: /^reasoning/ }),
    );
    await save(user);

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    expect(
      (captured.bodies[0] as Record<string, unknown>).supported_features,
    ).toEqual(["tools", "reasoning", "web_search"]);
  });

  it("adds an unrecognised capability typed by hand", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal(
      "fetch",
      routes(model({ supported_features: ["tools"] }), [price()], captured),
    );
    renderScreen();
    await ready();
    await user.type(
      group("Features").getByLabelText("Other features"),
      "web_search, citations",
    );
    await save(user);

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    expect(
      (captured.bodies[0] as Record<string, unknown>).supported_features,
    ).toEqual(["tools", "web_search", "citations"]);
  });

  it("does not list a value twice when it is both ticked and typed", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal(
      "fetch",
      routes(model({ supported_features: ["tools"] }), [price()], captured),
    );
    renderScreen();
    await ready();
    await user.type(
      group("Features").getByLabelText("Other features"),
      "tools",
    );
    await save(user);

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    expect(
      (captured.bodies[0] as Record<string, unknown>).supported_features,
    ).toEqual(["tools"]);
  });

  it("keeps the accepts and produces sets apart", async () => {
    // Both offer a box called "image", and they mean different things. If the
    // legend did not name the group they would be indistinguishable — to a
    // screen reader as much as to this test.
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal(
      "fetch",
      routes(model({ output_modalities: ["text"] }), [price()], captured),
    );
    renderScreen();
    await ready();
    await user.click(
      group("Accepts").getByRole("checkbox", { name: /^image/ }),
    );
    await save(user);

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    const body = captured.bodies[0] as Record<string, unknown>;
    expect(body.input_modalities).toEqual(["text", "image"]);
    expect(body.output_modalities).toEqual(["text"]);
  });

  it("can correct a mis-inferred kind", async () => {
    // Discovery reads the kind off modality tags. Getting it wrong takes the
    // model off the only route that would serve it.
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal("fetch", routes(model(), [price()], captured));
    renderScreen();
    await ready();
    await user.selectOptions(screen.getByLabelText("Kind"), "embedding");
    await save(user);

    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    expect((captured.bodies[0] as Record<string, unknown>).kind).toBe(
      "embedding",
    );
  });

  it("offers the transcription kind", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal("fetch", routes(model(), [price()], captured));
    renderScreen();
    await ready();
    await user.selectOptions(screen.getByLabelText("Kind"), "transcription");
    await save(user);
    await waitFor(() => expect(captured.bodies.length).toBeGreaterThan(0));
    expect((captured.bodies[0] as Record<string, unknown>).kind).toBe(
      "transcription",
    );
  });

  it("prices a speech model by the character, with no token rate typed", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal("fetch", routes(model({ kind: "speech" }), [price()], captured));
    renderScreen();
    await ready();

    const append = screen.getByRole("button", { name: "Add price" });
    expect(append).toBeDisabled();
    await user.type(screen.getByLabelText("Per million characters"), "15");
    await user.click(append);

    await waitFor(() => expect(captured.prices.length).toBe(1));
    const body = captured.prices[0] as Record<string, unknown>;
    expect(body.per_mchar).toBe("15");
    expect(body.input_per_mtok).toBe("0");
    expect(body.output_per_mtok).toBe("0");
  });

  // Every price box the form has, and the API field each one fills.
  const BOXES = {
    "Input per Mtok": "input_per_mtok",
    "Output per Mtok": "output_per_mtok",
    "Cache read per Mtok": "cache_read_per_mtok",
    "Cache write per Mtok": "cache_write_per_mtok",
    "Per search": "per_search",
    "Per page": "per_page",
    "Per minute of audio": "per_minute",
    "Per million characters": "per_mchar",
    "Per image": "per_image",
    "Per image, by size": "per_image_by_size",
    "Per extra megapixel": "per_extra_megapixel",
  } as const;
  type Box = keyof typeof BOXES;

  const CHAT_BOXES: Box[] = [
    "Input per Mtok",
    "Output per Mtok",
    "Cache read per Mtok",
    "Cache write per Mtok",
    "Per search",
  ];

  // kind, boxes shown outright, boxes under "Priced by token instead", the
  // least that completes a price.
  it.each<[string, Box[], Box[], Box[]]>([
    ["chat", CHAT_BOXES, [], ["Input per Mtok", "Output per Mtok"]],
    ["something-new", CHAT_BOXES, [], ["Input per Mtok", "Output per Mtok"]],
    [
      "decision",
      CHAT_BOXES.filter((box) => box !== "Per search"),
      [],
      ["Input per Mtok", "Output per Mtok"],
    ],
    [
      "embedding",
      ["Input per Mtok", "Cache read per Mtok", "Cache write per Mtok"],
      [],
      ["Input per Mtok"],
    ],
    ["rerank", ["Input per Mtok"], [], ["Input per Mtok"]],
    ["ocr", ["Per page"], [], ["Per page"]],
    [
      "transcription",
      ["Per minute of audio"],
      ["Input per Mtok", "Output per Mtok"],
      ["Per minute of audio"],
    ],
    [
      "speech",
      ["Per million characters", "Input per Mtok"],
      [],
      ["Per million characters"],
    ],
    [
      "image",
      ["Per image", "Per image, by size", "Per extra megapixel"],
      ["Input per Mtok", "Output per Mtok", "Cache read per Mtok"],
      ["Per image"],
    ],
    ["search", ["Per search"], [], ["Per search"]],
  ])(
    "asks a %s model for the rates it is billed by, and takes the least of them",
    async (kind, main, byToken, least) => {
      const user = userEvent.setup({ delay: null });
      const captured: Captured = { bodies: [], prices: [] };
      vi.stubGlobal(
        "fetch",
        routes(
          model({ kind: kind as AdminModel["kind"] }),
          [price()],
          captured,
        ),
      );
      renderScreen();
      await ready();

      const append = screen.getByRole("button", { name: "Add price" });
      for (const box of Object.keys(BOXES) as Box[]) {
        const field = screen.queryByLabelText(box);
        if (main.includes(box)) {
          expect(field, box).toBeInTheDocument();
          expect(field?.closest("details"), box).toBeNull();
        } else if (byToken.includes(box)) {
          const folded = field?.closest("details");
          expect(folded, box).not.toHaveAttribute("open");
          expect(folded, box).toHaveTextContent("Priced by token instead");
        } else {
          expect(field, box).toBeNull();
        }
      }
      expect(screen.getByLabelText("Effective from")).toBeInTheDocument();
      expect(append).toBeDisabled();

      for (const box of least) await user.type(screen.getByLabelText(box), "2");
      await user.click(append);

      await waitFor(() => expect(captured.prices.length).toBe(1));
      // Everything else goes as the zero or null it always did.
      const sent: Record<string, string | null> = {
        input_per_mtok: "0",
        output_per_mtok: "0",
      };
      for (const field of Object.values(BOXES).slice(2)) sent[field] = null;
      for (const box of least) sent[BOXES[box]] = "2";
      expect(captured.prices[0]).toEqual({ ...sent, effective_from: null });
    },
  );

  it.each([
    [
      "transcription",
      { per_minute: "0.006", input_per_mtok: "0", output_per_mtok: "0E-12" },
      { per_minute: "0.006", input_per_mtok: "0", output_per_mtok: "0" },
      false,
    ],
    [
      "transcription",
      { per_minute: "0", input_per_mtok: "2.5", output_per_mtok: "10" },
      { per_minute: null, input_per_mtok: "2.5", output_per_mtok: "10" },
      true,
    ],
    [
      "image",
      { per_image: "0", input_per_mtok: "5", output_per_mtok: "40" },
      { per_image: null, input_per_mtok: "5", output_per_mtok: "40" },
      true,
    ],
    [
      "speech",
      { per_mchar: "15", input_per_mtok: "0" },
      { per_mchar: "15", input_per_mtok: "0" },
      false,
    ],
    // A rate the kind is not billed by stays behind.
    [
      "ocr",
      { per_page: "0.01", input_per_mtok: "2", per_minute: "3" },
      { per_page: "0.01", input_per_mtok: "0", per_minute: null },
      false,
    ],
  ] as const)(
    "copies a %s model's current price into one that can be added",
    async (kind, rates, sent, opens) => {
      const user = userEvent.setup({ delay: null });
      const captured: Captured = { bodies: [], prices: [] };
      vi.stubGlobal(
        "fetch",
        routes(model({ kind }), [price({ ...rates })], captured),
      );
      renderScreen();
      await ready();

      const copy = screen.getByRole("button", { name: "Copy current values" });
      await waitFor(() => expect(copy).toBeEnabled());
      await user.click(copy);
      const folded = screen
        .queryByText("Priced by token instead")
        ?.closest("details");
      if (folded) expect(folded.open).toBe(opens);
      await user.click(screen.getByRole("button", { name: "Add price" }));

      await waitFor(() => expect(captured.prices.length).toBe(1));
      expect(captured.prices[0]).toMatchObject(sent);
    },
  );

  it.each([
    ["ocr", [{ per_page: "0.01", input_per_mtok: "0", output_per_mtok: "0" }], ["Per page"]],
    // Older history, from before the model's kind was corrected.
    [
      "ocr",
      [{ per_page: "0.01", input_per_mtok: "0", output_per_mtok: "0" }, {}],
      ["Input / Mtok", "Output / Mtok", "Per page"],
    ],
    [
      "transcription",
      [{ per_minute: "0.006", input_per_mtok: "0", output_per_mtok: "0" }],
      ["Per minute"],
    ],
    ["rerank", [{ output_per_mtok: "0" }], ["Input / Mtok"]],
  ] as const)(
    "heads a %s model's history with the columns that mean something (%#)",
    async (kind, rows, headers) => {
      vi.stubGlobal(
        "fetch",
        routes(
          model({ kind }),
          rows.map((row, index) => price({ id: `p${index}`, ...row })),
        ),
      );
      renderScreen();
      await ready();

      const table = await screen.findByRole("table");
      expect(
        within(table)
          .getAllByRole("columnheader")
          .map((header) => header.textContent),
      ).toEqual(["Effective from", ...headers, "Source"]);
    },
  );

  it.each(["chat", "transcription"] as const)(
    "keeps a %s model's price blocked with one token rate typed",
    async (kind) => {
      const user = userEvent.setup({ delay: null });
      vi.stubGlobal("fetch", routes(model({ kind }), [price()]));
      renderScreen();
      await ready();

      await user.type(screen.getByLabelText("Input per Mtok"), "1");
      const append = screen.getByRole("button", { name: "Add price" });
      expect(append).toBeDisabled();
      await user.type(screen.getByLabelText("Output per Mtok"), "2");
      expect(append).toBeEnabled();
    },
  );

  it.each([
    ["chat", {}, "current: €1.00 in / €2.00 out"],
    [
      "transcription",
      { per_minute: "0.006", input_per_mtok: "0", output_per_mtok: "0" },
      "current: Per minute €0.006",
    ],
    [
      "transcription",
      { per_minute: "0.006", input_per_mtok: "2.5", output_per_mtok: "10" },
      "current: Per minute €0.006 · In €2.50 / Mtok · Out €10.00 / Mtok",
    ],
    ["ocr", { per_page: "0.01" }, "current: Per page €0.01"],
    // Billed per token: nothing in its own unit to show.
    ["transcription", {}, "current: €1.00 in / €2.00 out"],
  ] as const)(
    "heads a %s model's price history with the rates it is metered on",
    async (kind, rates, headline) => {
      vi.stubGlobal(
        "fetch",
        routes(model({ kind }), [price({ ...rates })]),
      );
      renderScreen();
      await ready();

      expect(
        await screen.findByText((_, node) => node?.textContent === headline),
      ).toBeInTheDocument();
    },
  );

  it.each([
    ["Per image", "0.04", "per_image", "0.04"],
    // A model given away is stated as zero, and still needs no token rates.
    ["Per image", "0", "per_image", "0"],
    [
      "Per image, by size",
      "1024x1024=0.04",
      "per_image_by_size",
      { "1024x1024": "0.04" },
    ],
  ])(
    "prices an image model by %s = %s, with no token rate typed",
    async (label, typed, field, sent) => {
      const user = userEvent.setup({ delay: null });
      const captured: Captured = { bodies: [], prices: [] };
      vi.stubGlobal(
        "fetch",
        routes(model({ kind: "image" }), [price()], captured),
      );
      renderScreen();
      await ready();

      const append = screen.getByRole("button", { name: "Add price" });
      expect(append).toBeDisabled();
      await user.type(screen.getByLabelText(label), typed);
      await user.click(append);

      await waitFor(() => expect(captured.prices.length).toBe(1));
      const body = captured.prices[0] as Record<string, unknown>;
      expect(body[field]).toEqual(sent);
      expect(body.input_per_mtok).toBe("0");
      expect(body.output_per_mtok).toBe("0");
    },
  );

  it("still needs both token rates from an image model with no picture rate", async () => {
    // A blank output rate would be stored as zero and give the pictures away.
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal("fetch", routes(model({ kind: "image" }), [price()]));
    renderScreen();
    await ready();

    await user.type(screen.getByLabelText("Input per Mtok"), "5");
    expect(screen.getByRole("button", { name: "Add price" })).toBeDisabled();
    // Nor does a picture rate turn half a token price into a whole one.
    await user.type(screen.getByLabelText("Per image"), "0");
    expect(screen.getByRole("button", { name: "Add price" })).toBeDisabled();
    await user.type(screen.getByLabelText("Output per Mtok"), "40");
    expect(screen.getByRole("button", { name: "Add price" })).toBeEnabled();
  });

  it("shows the price history beside the model, not on another screen", async () => {
    vi.stubGlobal(
      "fetch",
      routes(model(), [
        price({
          id: "p2",
          input_per_mtok: "3.000000000000",
          effective_from: "2026-09-01T10:00:00Z",
        }),
        price(),
      ]),
    );
    renderScreen();
    await ready();

    const history = within(await screen.findByRole("table"));
    expect(history.getByText("€3.00")).toBeInTheDocument();
    expect(history.getByText("€1.00")).toBeInTheDocument();
  });

  it("shows a stated zero per image as €0.00 and an unset rate as a dash", async () => {
    // A free image model (Cortecs' stable-diffusion-xl-base-1.0) must read as
    // free, not as a rate nobody set.
    vi.stubGlobal(
      "fetch",
      routes(model({ kind: "image" }), [
        price({
          input_per_mtok: "1.000000000000",
          output_per_mtok: "2.000000000000",
          per_image: "0",
        }),
        price({ id: "p2" }),
      ]),
    );
    renderScreen();
    await ready();

    const history = within(await screen.findByRole("table"));
    expect(history.getByText("€0.00")).toBeInTheDocument();
    expect(history.getAllByText("—").length).toBeGreaterThan(0);
  });

  it("marks a price that has not taken effect yet", async () => {
    // A scheduled price is not the current one, and a table that showed both
    // identically would have an operator reading next month's rate as today's.
    const future = new Date(Date.now() + 86_400_000).toISOString();
    vi.stubGlobal(
      "fetch",
      routes(model(), [price({ effective_from: future })]),
    );
    renderScreen();
    await ready();

    expect(await screen.findByText("Scheduled")).toBeInTheDocument();
  });

  it("warns on the model's own page that it has no price", async () => {
    // The dangerous state: catalogued, granted, unpriced — it serves happily
    // and records a cost of zero. It used to be visible only in the listing or
    // on a separate pricing screen nobody had a reason to open.
    vi.stubGlobal("fetch", routes(model({ current_price: null }), []));
    renderScreen();
    await ready();

    expect(
      await screen.findByText("This model has no price"),
    ).toBeInTheDocument();
  });

  it("appends a price, including the cache rates no screen used to offer", async () => {
    // The API has always accepted cache rates. Without them a provider that
    // bills cache reads at a fraction of the input rate is billed here at the
    // full one, so the ledger and the invoice diverge on exactly the requests
    // the cache was meant to make cheaper.
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal("fetch", routes(model(), [price()], captured));
    renderScreen();
    await ready();

    await user.type(screen.getByLabelText("Input per Mtok"), "1.5");
    await user.type(screen.getByLabelText("Output per Mtok"), "3");
    await user.type(screen.getByLabelText("Cache read per Mtok"), "0.15");
    await user.click(screen.getByRole("button", { name: "Add price" }));

    await waitFor(() => expect(captured.prices.length).toBe(1));
    const body = captured.prices[0] as Record<string, unknown>;
    expect(body.input_per_mtok).toBe("1.5");
    expect(body.cache_read_per_mtok).toBe("0.15");
    // Omitted rather than zero: "not priced this way" and "free" are different
    // facts, and one of them is a decision somebody made.
    expect(body.cache_write_per_mtok).toBeNull();
    expect(body.per_image).toBeNull();
  });

  it("will not add a price with a rate missing", async () => {
    const user = userEvent.setup({ delay: null });
    const captured: Captured = { bodies: [], prices: [] };
    vi.stubGlobal("fetch", routes(model(), [price()], captured));
    renderScreen();
    await ready();

    await user.type(screen.getByLabelText("Input per Mtok"), "1.5");
    expect(screen.getByRole("button", { name: "Add price" })).toBeDisabled();
  });

  it("grants and revokes a group from the same page", async () => {
    const user = userEvent.setup({ delay: null });
    const calls: string[] = [];
    const base = routes(model());
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (
          url.includes("/models/m1") &&
          (init?.method === "PUT" || init?.method === "DELETE")
        ) {
          calls.push(`${init?.method} ${url}`);
          return new Response(null, { status: 204 });
        }
        return base(input, init);
      }),
    );
    renderScreen();
    await ready();

    // `research` already has it, `teaching` does not — so one click is a
    // revocation and the other a grant, and they are different verbs.
    await user.click(await screen.findByRole("checkbox", { name: "teaching" }));
    await waitFor(() =>
      expect(calls).toEqual(["PUT /api/admin/groups/g2/models/m1"]),
    );

    await user.click(screen.getByRole("checkbox", { name: "research" }));
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1]).toBe("DELETE /api/admin/groups/g1/models/m1");
  });

  it("says when the provider behind the model is switched off", async () => {
    // The model's own status says Active and it serves nobody. Without this the
    // page would be confidently wrong about the only thing it is asked.
    vi.stubGlobal("fetch", routes(model({ provider_is_active: false })));
    renderScreen();
    await ready();

    expect(await screen.findByText("acme is deactivated")).toBeInTheDocument();
  });

  it("names the aliases pointing here and links to Routing", async () => {
    // The reason this section exists (ADR 0101, decision 8): deleting or
    // deactivating this model is what breaks those names, and an
    // administrator should not have to know aliases exist to be told one is
    // about to stop working.
    vi.stubGlobal(
      "fetch",
      routes(
        model({
          aliases_pointing_here: [
            { id: "a1", name: "fast", is_active: true },
            { id: "a2", name: "quick", is_active: false },
          ],
        }),
        [],
        { bodies: [], prices: [] },
      ),
    );
    renderScreen();
    await ready();

    expect(screen.getByText("Aliases pointing here")).toBeInTheDocument();
    expect(screen.getByText("fast")).toBeInTheDocument();
    expect(screen.getByText("quick")).toBeInTheDocument();
  });

  it("shows no aliases section when nothing points here", async () => {
    vi.stubGlobal(
      "fetch",
      routes(model({ aliases_pointing_here: [] }), [], {
        bodies: [],
        prices: [],
      }),
    );
    renderScreen();
    await ready();
    expect(screen.queryByText("Aliases pointing here")).toBeNull();
  });

  it("the delete confirmation names the aliases that will lose their target", async () => {
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      routes(
        model({
          aliases_pointing_here: [{ id: "a1", name: "fast", is_active: true }],
        }),
        [],
        { bodies: [], prices: [] },
      ),
    );
    renderScreen();
    await ready();

    await user.click(screen.getByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    // Both the count and the name, because "some aliases will break" is not
    // something anybody can act on.
    expect(within(dialog).getByText(/1 alias points here/)).toBeInTheDocument();
    expect(within(dialog).getByText("fast")).toBeInTheDocument();
  });
});

describe("AdminModelDetail price form", () => {
  it("says a new price replaces the whole current one, and copies the current values", async () => {
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      routes(model(), [
        price({ cache_read_per_mtok: "0.1" }),
      ]),
    );
    renderScreen();
    await ready();
    expect(
      screen.getByText(/^A new price replaces the whole current price\./),
    ).toBeInTheDocument();

    const copy = screen.getByRole("button", { name: "Copy current values" });
    await waitFor(() => expect(copy).toBeEnabled());
    await user.click(copy);
    expect(screen.getByLabelText("Input per Mtok")).toHaveValue(1);
    expect(screen.getByLabelText("Output per Mtok")).toHaveValue(2);
    expect(screen.getByLabelText("Cache read per Mtok")).toHaveValue(0.1);
  });

  it("shows a self-hosted default price as free (self-hosted)", async () => {
    vi.stubGlobal(
      "fetch",
      routes(model(), [price({ source: "self_hosted_default" })]),
    );
    renderScreen();
    await ready();
    expect(await screen.findByText("free (self-hosted)")).toBeInTheDocument();
  });

  async function copyCurrentValues(user: ReturnType<typeof userEvent.setup>) {
    const copy = screen.getByRole("button", { name: "Copy current values" });
    await waitFor(() => expect(copy).toBeEnabled());
    await user.click(copy);
  }

  it.each([
    [
      "rerank",
      { output_per_mtok: "3", cache_read_per_mtok: "0.1" },
      ["Output per Mtok", "Cache read per Mtok"],
    ],
    ["embedding", { output_per_mtok: "3" }, ["Output per Mtok"]],
    [
      "transcription",
      {
        per_minute: "0.006",
        input_per_mtok: "0",
        output_per_mtok: "0",
        cache_read_per_mtok: "0.1",
      },
      ["Cache read per Mtok"],
    ],
    [
      "image",
      {
        per_image: "0.04",
        input_per_mtok: "0",
        output_per_mtok: "0",
        cache_write_per_mtok: "0.2",
      },
      ["Cache write per Mtok"],
    ],
    [
      "image",
      {
        per_image: "0.04",
        input_per_mtok: "0",
        output_per_mtok: "0",
        cache_read_per_mtok: "0.2",
      },
      [],
    ],
  ] as const)(
    "keeps a %s model's charged rates that its kind does not list (%#)",
    async (kind, rates, extra) => {
      const user = userEvent.setup({ delay: null });
      const captured: Captured = { bodies: [], prices: [] };
      vi.stubGlobal(
        "fetch",
        routes(model({ kind }), [price({ ...rates })], captured),
      );
      renderScreen();
      await ready();

      // There before anything is copied.
      for (const box of extra) {
        expect(await screen.findByLabelText(box)).toBeInTheDocument();
      }
      await copyCurrentValues(user);
      await user.click(screen.getByRole("button", { name: "Add price" }));

      await waitFor(() => expect(captured.prices.length).toBe(1));
      const charged = Object.fromEntries(
        Object.entries(rates).filter(([, rate]) => rate !== "0"),
      );
      expect(captured.prices[0]).toMatchObject(charged);
    },
  );

  it.each([
    ["ocr", { per_page: "0.01", input_per_mtok: "2", per_minute: "3" }],
    ["decision", { per_search: "0.01", per_page: "1", per_image: "1" }],
  ] as const)(
    "shows no box for a rate a %s model can never be billed",
    async (kind, rates) => {
      vi.stubGlobal("fetch", routes(model({ kind }), [price({ ...rates })]));
      renderScreen();
      await ready();
      await screen.findByRole("table");

      for (const box of ["Per minute of audio", "Per search", "Per image"]) {
        expect(screen.queryByLabelText(box), box).toBeNull();
      }
      if (kind === "ocr") {
        expect(screen.queryByLabelText("Input per Mtok")).toBeNull();
      }
    },
  );

  it("does not take blank sizes as an image model's price", async () => {
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal("fetch", routes(model({ kind: "image" }), [price()]));
    renderScreen();
    await ready();

    await user.type(screen.getByLabelText("Per image, by size"), "  ");
    expect(screen.getByRole("button", { name: "Add price" })).toBeDisabled();
  });

  it("does not fold token rates away while one is filled in", async () => {
    const user = userEvent.setup({ delay: null });
    vi.stubGlobal(
      "fetch",
      routes(model({ kind: "transcription" }), [price()]),
    );
    renderScreen();
    await ready();

    const summary = screen.getByText("Priced by token instead");
    const folded = summary.closest("details")!;
    await user.click(summary);
    expect(folded.open).toBe(true);
    await user.type(screen.getByLabelText("Input per Mtok"), "1");
    await user.click(summary);
    expect(folded.open).toBe(true);
    await user.clear(screen.getByLabelText("Input per Mtok"));
    await user.click(summary);
    await waitFor(() => expect(folded.open).toBe(false));
  });

  it.each([
    ["search", false],
    ["chat", true],
  ] as const)(
    "hides the per-search column of a %s model on a narrow screen: %s",
    async (kind, hidden) => {
      vi.stubGlobal(
        "fetch",
        routes(model({ kind }), [price({ per_search: "0.005" })]),
      );
      renderScreen();
      await ready();

      const header = await screen.findByRole("columnheader", {
        name: "Per search",
      });
      // The history stacks into cards on a phone, so the column is dropped only
      // where the table is a table and too narrow for it.
      expect(header.classList.contains("max-lg:sm:hidden")).toBe(hidden);
    },
  );
});

describe("parseSizeRates", () => {
  it("reads size=rate pairs into strings, sizes lower-cased", () => {
    expect(parseSizeRates("1024x1024=0.04, 1792X1024=0.08")).toEqual({
      "1024x1024": "0.04",
      "1792x1024": "0.08",
    });
  });

  it("treats an empty field as no per-size rates", () => {
    expect(parseSizeRates("   ")).toBeNull();
  });

  it("refuses anything it cannot read, so the form never sends a guess", () => {
    expect(parseSizeRates("1024x1024 0.04")).toBeUndefined();
    expect(parseSizeRates("1024x1024=-1")).toBeUndefined();
    expect(parseSizeRates("1024x1024=abc")).toBeUndefined();
  });
});
