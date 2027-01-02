import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { ToastProvider } from "@llmp/ui";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AdminProviderCatalogueEditor } from "./AdminProviderCatalogueEditor";

const saveMutate = vi.fn();
const createMutate = vi.fn();
const validateMutate = vi.fn();

const mockDetail = {
  entry: {
    id: "chutes",
    name: "Chutes",
    description: null,
    plugin: "generic",
    base_url: "https://llm.chutes.ai/v1",
    base_url_example: null,
    notes: [],
    prefix: "",
    region: "us",
    region_note: null,
    retention: {
      status: null,
      zero_data_retention: null,
      zero_data_retention_available: null,
      retention_days: 30,
      trains_on_customer_data: null,
      note: null,
      source_url: null,
    },
    sources: [],
    price_hints: [],
    origins: [{ field: "name", layer: "console" as const, file: "chutes" }],
    model_list: {
      currency: "USD",
      price_per: "million_tokens" as const,
      fields: { input_price: "pricing.prompt" },
      inputs: {},
      features: {},
    },
    models: {
      "demo-model": {
        kind: "chat",
        context_window: 128000,
        max_output_tokens: null,
        input_modalities: null,
        features: null,
        reasoning_efforts: null,
      },
    },
    price_file_tag: null,
    models_dev_tag: null,
    thinking_field: null,
    has_console_override: true,
    has_base_layer: false,
  },
  console_patch: {
    name: "Chutes",
    plugin: "generic",
    base_url: "https://llm.chutes.ai/v1",
    region: "us",
    model_list: {
      currency: "USD",
      price_per: "million_tokens",
      fields: { input_price: "pricing.prompt" },
    },
    models: {
      "demo-model": { kind: "chat", context_window: 128000 },
    },
    retention: { retention_days: 30 },
  },
  yaml: "providers:\n  - id: chutes\n    name: Chutes\n",
  linked_provider_count: 0,
  linked_providers: [],
};

vi.mock("../lib/admin", () => ({
  useProviderPlugins: () => ({
    data: [
      {
        name: "generic",
        label: "Generic (OpenAI-compatible)",
        description: "Generic",
        kind: "provider",
        protocol: "openai",
        billing_modes: ["own_prices"],
        default_billing_mode: "own_prices",
        default_base_url: null,
        base_url_options: [],
        self_hosted: false,
        requires_api_key: true,
        supports_decisions: false,
        offers_search_models: false,
        reads_generic_list: true,
        takes_thinking_field: true,
        is_default: true,
      },
    ],
    isLoading: false,
  }),
  useCatalogueEntry: () => ({ data: mockDetail, isLoading: false }),
  useCreateCatalogueEntry: () => ({ mutate: createMutate, isPending: false }),
  useSaveCatalogueEntry: () => ({ mutate: saveMutate, isPending: false }),
  useValidateCatalogueEntry: () => ({ mutate: validateMutate, isPending: false }),
}));

describe("AdminProviderCatalogueEditor", () => {
  beforeEach(() => {
    saveMutate.mockReset();
    createMutate.mockReset();
    validateMutate.mockReset();
  });

  it("preserves hidden fields when saving in Form mode", () => {
    const qc = new QueryClient();
    render(
      <QueryClientProvider client={qc}>
        <ToastProvider>
          <MemoryRouter initialEntries={["/admin/providers/catalogue/edit/chutes"]}>
            <Routes>
              <Route
                path="/admin/providers/catalogue/edit/:entryId"
                element={<AdminProviderCatalogueEditor mode="edit" />}
              />
            </Routes>
          </MemoryRouter>
        </ToastProvider>
      </QueryClientProvider>,
    );

    const saveButtons = screen.getAllByRole("button", { name: "Save" });
    fireEvent.click(saveButtons[0]!);

    expect(saveMutate).toHaveBeenCalledTimes(1);
    const callArg = saveMutate.mock.calls[0]![0];
    expect(callArg.entryId).toBe("chutes");
    expect(callArg.body.entry.model_list).toEqual(mockDetail.console_patch.model_list);
    expect(callArg.body.entry.models).toEqual(mockDetail.console_patch.models);
    expect(callArg.body.entry.retention).toEqual({ retention_days: 30 });
  });
});
