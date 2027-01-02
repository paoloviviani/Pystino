import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { ApiError, request } from "./api";
import { type Scope, useScopeName } from "./scope";
import { MAX_LIMIT, type Page, type PageQuery, pageParams } from "./paging";
import type {
  PriceRefresh,
  ByokModel,
  ByokProvider,
  AdminAlias,
  AdminGroup,
  AdminModel,
  AdminModelPage,
  AdminProvider,
  AdminUser,
  BundledUserCreateInput,
  BundledUserCreated,
  CatalogueDiscovery,
  DeletePreview,
  DeleteUserResult,
  IdentityEvent,
  LimitRule,
  QuotaHealth,
  QuotaReconcileResult,
  MergeInput,
  MergePreview,
  MergeResult,
  ModelImportItem,
  ModelProbe,
  ModelImportResponse,
  OidcPolicy,
  OidcPolicyInput,
  OidcPolicyPreview,
  InvitedUser,
  InviteText,
  UserCreateInput,
  UserStatus,
  UserStatusCounts,
  ModelKind,
  Price,
  SearchPrice,
  CatalogueDeleteResult,
  CatalogueEntry,
  CatalogueEntryDetail,
  CatalogueImportResult,
  CatalogueStatus,
  CatalogueValidateResult,
  ProviderPlugin,
  ProviderTestResult,
  QuotaReset,
  UserQuotaSummary,
  UserQuotaUsage,
  RedactionPolicy,
  RedactionPreview,
  RedactionStatus,
  EmailSettings,
  EmailTestResult,
  GroupCapabilityBulkInput,
  GroupCreateInput,
  GroupUpdateInput,
  SeenGroup,
  SeenGroupImport,
  DirectoryPerson,
  IdentityProvider,
  SearchBackendDeleteResult,
  SyncAdapter,
  SyncRun,
  UsageReport,
  PublicSource,
} from "./types";

/**
 * Administrative queries and mutations.
 *
 * Every mutation invalidates the keys its change could have affected, listed
 * explicitly rather than by clearing the cache. A mutation that succeeds while
 * the screen still shows the old number reads as a backend bug, and it is the
 * commonest way for an admin UI to lie.
 */

function makeKeys(root: string) {
  return {
    providers: [root, "providers"] as const,
    models: [root, "models"] as const,
    // Prefixed by `models`, so every mutation that invalidates the catalogue
    // refreshes an open model page too — which is the whole reason the page can
    // afford to be a second view of the same row rather than its own cache.
    model: (modelId: string) => [root, "models", modelId] as const,
    searchPrices: [root, "search-prices"] as const,
    prices: (modelId: string) => [root, "models", modelId, "prices"] as const,
    // Prefixed by `models`, deliberately, not a sibling of it: a retarget or a
    // grant change has to refresh an open model page too, because the model page
    // shows which aliases point at it (ADR 0101). Putting aliases under
    // `[root, "aliases"]` would mean every alias mutation had to remember to
    // invalidate the catalogue as well.
    aliases: [root, "models", "aliases"] as const,
    alias: (aliasId: string) => [root, "models", "aliases", aliasId] as const,
    discovery: [root, "models", "discover"] as const,
    groups: [root, "groups"] as const,
    groupMembers: (groupId: string) =>
      [root, "groups", groupId, "members"] as const,
    seenGroups: [root, "groups", "seen"] as const,
    limits: [root, "limits"] as const,
    quotaHealth: [root, "quota", "health"] as const,
    resets: (ruleId: string) => [root, "limits", ruleId, "resets"] as const,
    quotaUsage: [root, "quota-usage"] as const,
    users: [root, "users"] as const,
    pendingErasures: [root, "erasures", "pending"] as const,
    identityEvents: (userId: string) =>
      [root, "identity-events", userId] as const,
    email: [root, "email"] as const,
    identityProviders: [root, "identity-providers"] as const,
    syncRuns: (id: string) => [root, "identity-providers", id, "runs"] as const,
    directory: (id: string) =>
      [root, "identity-providers", id, "directory"] as const,
    oidcPolicy: [root, "oidc-policy"] as const,
    redaction: [root, "redaction"] as const,
    providerPlugins: [root, "provider-plugins"] as const,
    providerCatalogue: [root, "provider-catalogue"] as const,
    providerCatalogueStatus: [root, "provider-catalogue", "status"] as const,
    providerCatalogueEntry: (entryId: string) =>
      [root, "provider-catalogue", entryId] as const,
    byokProviders: [root, "byok", "providers"] as const,
    byokModels: [root, "byok", "models"] as const,
    report: (query: string) => [root, "report", query] as const,
  };
}

export const adminKeys = makeKeys("admin");

/** A user's own private catalogue is cached apart from the deployment's. */
const byokKeys = makeKeys("byok");

/**
 * The endpoints and cache keys for the catalogue being managed: the
 * deployment's, or the signed-in user's own (see lib/scope.ts).
 */
function scopeOf(scope: Scope) {
  return scope === "me"
    ? { base: "/api/me", keys: byokKeys }
    : { base: "/api/admin", keys: adminKeys };
}

function useScope() {
  return scopeOf(useScopeName());
}

/**
 * Every listing is a page now, so the window is part of the cache key.
 *
 * Note what is *not* here: the mutations below still invalidate the bare key
 * (`["admin", "users"]`), which prefix-matches every page of it. A mutation
 * that only invalidated the page the operator happens to be on would leave the
 * others stale in the cache, to be shown unchanged the moment they page back.
 */
function pagedKey(base: readonly string[], search: string) {
  return [...base, search] as const;
}

/** No 4xx is retried: the request will be just as wrong the second time. */
function retryUnlessRejected(failureCount: number, error: unknown): boolean {
  if (error instanceof ApiError && error.status < 500) return false;
  return failureCount < 2;
}

// -- providers ---------------------------------------------------------------

/**
 * Keeps the previous page on screen while the next one loads.
 *
 * Without it every keystroke in a search box blanks the table to a spinner,
 * which reads as the results having gone away.
 */
const pagedOptions = {
  placeholderData: keepPreviousData,
  retry: retryUnlessRejected,
} as const;

export function useProviders(query: PageQuery = { limit: MAX_LIMIT }) {
  const { base, keys } = useScope();
  const search = pageParams(query);
  return useQuery({
    queryKey: pagedKey(keys.providers, search),
    queryFn: () => request<Page<AdminProvider>>(`${base}/providers?${search}`),
    ...pagedOptions,
  });
}

export interface ProviderInput {
  name?: string;
  description?: string | null;
  base_url?: string;
  /**
   * Three-way, matching the API: omitted keeps the stored key, a value replaces
   * it, an empty string clears it. A plain optional string cannot express
   * "remove the credential", so the form must send `undefined` and not `""`
   * when the field was left alone.
   */
  api_key?: string;
  extra_headers?: Record<string, string>;
  is_active?: boolean;
  plugin?: string | null;
  kind?: "provider" | "router" | "search" | "internal";
  billing_mode?: "own_prices" | "provider_reported";
  /**
   * Prepended to every model name this provider contributes. Setting or
   * changing it renames the models already here — the API does that, not the
   * console — and an empty string strips it back off.
   */
  prefix?: string;
  /** Link the row to a catalogue entry; on update an empty string unlinks. */
  catalogue_id?: string;
}

export function useCreateProvider() {
  const { base, keys } = useScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: ProviderInput) =>
      request<AdminProvider>(`${base}/providers`, {
        method: "POST",
        body: input,
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.providers }),
  });
}

/**
 * The redaction layer's current state.
 *
 * Not cached for long: the service-reachability check is the point, and a stale
 * "reachable" is exactly the wrong thing to show on a page someone opened
 * because requests are failing.
 */
/**
 * The provider types this deployment can offer.
 *
 * Long stale time: this changes when a package is installed, not while somebody
 * is filling in a form.
 */
/** The provider catalogue (built-in, file overrides, and console entries). */
export function useProviderCatalogue() {
  const { base, keys } = useScope();
  return useQuery({
    queryKey: keys.providerCatalogue,
    queryFn: () => request<CatalogueEntry[]>(`${base}/provider-catalogue`),
    // Changes apply live via CatalogueState without restarting the gateway.
    staleTime: 30_000,
  });
}

export function useCatalogueStatus() {
  return useQuery({
    queryKey: adminKeys.providerCatalogueStatus,
    queryFn: () =>
      request<CatalogueStatus>("/api/admin/provider-catalogue/status"),
    staleTime: 10_000,
  });
}

export function useCatalogueEntry(entryId: string | undefined) {
  return useQuery({
    queryKey: adminKeys.providerCatalogueEntry(entryId ?? ""),
    queryFn: () =>
      request<CatalogueEntryDetail>(
        `/api/admin/provider-catalogue/${encodeURIComponent(entryId!)}`,
      ),
    enabled: Boolean(entryId),
  });
}

function invalidateCatalogue(qc: ReturnType<typeof useQueryClient>) {
  void qc.invalidateQueries({ queryKey: adminKeys.providerCatalogue });
  void qc.invalidateQueries({ queryKey: adminKeys.providerCatalogueStatus });
  void qc.invalidateQueries({ queryKey: adminKeys.providers });
}

export function useCreateCatalogueEntry() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { entry?: Record<string, unknown>; yaml?: string }) =>
      request<CatalogueEntryDetail>("/api/admin/provider-catalogue", {
        method: "POST",
        body,
      }),
    onSuccess: () => invalidateCatalogue(qc),
  });
}

export function useSaveCatalogueEntry() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      entryId,
      body,
    }: {
      entryId: string;
      body: { entry?: Record<string, unknown>; yaml?: string };
    }) =>
      request<CatalogueEntryDetail>(
        `/api/admin/provider-catalogue/${encodeURIComponent(entryId)}`,
        { method: "PUT", body },
      ),
    onSuccess: (_data, { entryId }) => {
      invalidateCatalogue(qc);
      void qc.invalidateQueries({
        queryKey: adminKeys.providerCatalogueEntry(entryId),
      });
    },
  });
}

export function useDeleteCatalogueEntry() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (entryId: string) =>
      request<CatalogueDeleteResult>(
        `/api/admin/provider-catalogue/${encodeURIComponent(entryId)}`,
        { method: "DELETE" },
      ),
    onSuccess: () => invalidateCatalogue(qc),
  });
}

export function useValidateCatalogueEntry() {
  return useMutation({
    mutationFn: (body: { entry?: Record<string, unknown>; yaml?: string }) =>
      request<CatalogueValidateResult>("/api/admin/provider-catalogue/validate", {
        method: "POST",
        body,
      }),
  });
}

export function useImportCatalogueYaml() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { yaml: string; overwrite: boolean }) =>
      request<CatalogueImportResult>(
        "/api/admin/provider-catalogue/import-yaml",
        { method: "POST", body },
      ),
    onSuccess: () => invalidateCatalogue(qc),
  });
}

export function useReloadCatalogue() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () =>
      request<CatalogueStatus>("/api/admin/provider-catalogue/reload", {
        method: "POST",
      }),
    onSuccess: () => invalidateCatalogue(qc),
  });
}

export function useProviderPlugins() {
  const { base, keys } = useScope();
  return useQuery({
    queryKey: keys.providerPlugins,
    queryFn: () => request<ProviderPlugin[]>(`${base}/provider-plugins`),
    staleTime: 10 * 60_000,
  });
}

export function useRedactionStatus() {
  return useQuery({
    queryKey: adminKeys.redaction,
    queryFn: () => request<RedactionStatus>("/api/admin/redaction"),
    staleTime: 0,
    refetchOnMount: "always",
  });
}

/**
 * Enable one redaction engine, or switch the layer off.
 *
 * Writes the whole status document back into the cache from the response rather
 * than invalidating and refetching. The PUT returns the same shape precisely so
 * that the screen shows what the change produced — including `propagation_seconds`
 * and any warning it introduced — without a round trip in which the screen would
 * briefly show the old engine.
 */
export function useSetRedactionEngine() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      engine: string;
      reason: string;
      presidio_pattern_matching?: boolean | null;
      presidio_ner?: boolean | null;
      spacy_enabled?: boolean | null;
      gliner_enabled?: boolean | null;
    }) =>
      request<RedactionStatus>("/api/admin/redaction/engine", {
        method: "PUT",
        body,
      }),
    onSuccess: (status) => {
      client.setQueryData(adminKeys.redaction, status);
      // The detectors' switches ride on the engines report, and a policy editor follows them.
      void client.invalidateQueries({
        queryKey: ["admin", "privacy", "engines"],
      });
    },
  });
}

// `useSetRedactionPolicy` was here and is gone: it called
// `PUT /api/admin/redaction/policy`, which has never existed in the gateway,
// and no component referenced it. Since ADR 0038 the per-entity policy is set
// through a *scoped rule* — the deployment-wide one is the rule whose scope is
// `all` — so the endpoint it wanted was never going to be built. A hook aimed
// at a 404 is worse than no hook: the next person to need this would have
// wired it up and got a mystery.

/**
 * Run the real redaction path over a sample.
 *
 * A mutation rather than a query, for two reasons: it is a POST that runs the
 * detector, so it must happen when asked and not on a render; and its body is
 * the operator's sample text, which has no business in a cache key.
 */
export function usePreviewRedaction() {
  return useMutation({
    mutationFn: (body: {
      text: string;
      /** A policy that is not saved yet, previewed as the form stands. */
      policy?: RedactionPolicy;
      /** A saved policy. Neither: the environment's policy. */
      policy_id?: string;
    }) =>
      request<RedactionPreview>("/api/admin/redaction/preview", {
        method: "POST",
        body,
      }),
  });
}

export function useUpdateProvider() {
  const { base, keys } = useScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: ProviderInput & { id: string }) =>
      request<AdminProvider>(`${base}/providers/${id}`, {
        method: "PATCH",
        body,
      }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: keys.providers });
      // A deactivated provider takes its models out of service, and the
      // catalogue shows that per model.
      client.invalidateQueries({ queryKey: keys.models });
    },
  });
}

export function useDeleteProvider() {
  const { base, keys } = useScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      request<void>(`${base}/providers/${id}`, { method: "DELETE" }),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.providers }),
  });
}

/**
 * Delete a search backend, which the gateway answers with a cascade rather
 * than a refusal (ADR 0071): the backend and its tiers are one concept on the
 * search screen, so the tiers, their prices and their grants go with it, and
 * groups that searched with one of those tiers are switched to Off — named
 * in the response, so the screen can say who was affected instead of letting
 * it surface as a 404 the next time someone searches.
 *
 * A distinct hook from `useDeleteProvider`, because the response shape and
 * the blast radius differ: a tier deletion changes the group listings too,
 * which is why three keys are invalidated here and one there.
 */
export function useDeleteSearchBackend() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      request<SearchBackendDeleteResult>(`/api/admin/providers/${id}`, {
        method: "DELETE",
      }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: adminKeys.providers });
      client.invalidateQueries({ queryKey: adminKeys.models });
      client.invalidateQueries({ queryKey: adminKeys.groups });
    },
  });
}

/**
 * Test a provider's configuration.
 *
 * A failing test is a 200 with `ok: false`, so this mutation resolves rather
 * than rejects for a provider-side problem — the detail is the useful part and
 * an error state would hide it behind a generic message.
 */
export function useTestProvider() {
  const { base } = useScope();
  return useMutation({
    mutationFn: (id: string) =>
      request<ProviderTestResult>(`${base}/providers/${id}/test`, {
        method: "POST",
      }),
  });
}

/**
 * What refreshing a provider's prices from what it publishes now would change.
 * Fetched on demand (the dialog opens it) and never cached: it asks the provider.
 */
export function usePriceRefreshPreview(providerId: string | null) {
  const { base } = useScope();
  return useQuery({
    queryKey: ["price-refresh", base, providerId] as const,
    queryFn: () =>
      request<PriceRefresh>(`${base}/providers/${providerId}/price-refresh`),
    enabled: providerId !== null,
    gcTime: 0,
    staleTime: 0,
    retry: false,
  });
}

/** Append the provider's current price for the named models (all changed ones if none). */
export function useApplyPriceRefresh() {
  const { base, keys } = useScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      providerId,
      modelIds,
    }: {
      providerId: string;
      modelIds?: string[];
    }) =>
      request<PriceRefresh>(`${base}/providers/${providerId}/price-refresh`, {
        method: "POST",
        body: modelIds ? { model_ids: modelIds } : {},
      }),
    onSuccess: () => {
      // Prefixed by `models`, so an open model page's price list refreshes too.
      client.invalidateQueries({ queryKey: keys.models });
      client.invalidateQueries({ queryKey: ["price-refresh"] });
    },
  });
}

/**
 * Clear a provider's "out of credit" mark by hand. The provider row, its models
 * and the Summary page's attention list all show the mark, so all three refresh.
 */
export function useMarkProviderHealthy() {
  const { base, keys } = useScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      request<AdminProvider>(`${base}/providers/${id}/mark-healthy`, {
        method: "POST",
      }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: keys.providers });
      client.invalidateQueries({ queryKey: keys.models });
    },
  });
}

// -- catalogue ---------------------------------------------------------------

/** The server-side narrowing the Models screen asks for (all optional). */
export interface ModelFilterQuery {
  kind?: string;
  status?: string;
  provider_id?: string;
  /** `"true"` for models of self-hosted providers only. */
  local?: string;
  /** Only what the Models screen shows, ordered by provider then name. */
  catalogue?: string;
}

export function useModels(
  query: PageQuery = { limit: MAX_LIMIT },
  filters: ModelFilterQuery = {},
  enabled = true,
) {
  const { base, keys } = useScope();
  const search = pageParams(query, { ...filters });
  return useQuery({
    enabled,
    queryKey: pagedKey(keys.models, search),
    queryFn: () => request<AdminModelPage>(`${base}/models?${search}`),
    ...pagedOptions,
  });
}

/**
 * Every model of one provider, paged through to the end.
 *
 * `useModels` stops at one page (MAX_LIMIT), which silently hides models on a
 * large deployment; a picker that must offer them all asks the server for one
 * provider's models and follows `total` instead.
 */
export function useProviderModels(providerId: string) {
  const { base, keys } = useScope();
  return useQuery({
    queryKey: [...keys.models, "of-provider", providerId] as const,
    enabled: providerId !== "",
    retry: retryUnlessRejected,
    queryFn: async () => {
      const items: AdminModel[] = [];
      for (;;) {
        const search = pageParams(
          { limit: MAX_LIMIT, offset: items.length },
          { provider_id: providerId },
        );
        const page = await request<Page<AdminModel>>(
          `${base}/models?${search}`,
        );
        items.push(...page.items);
        if (page.items.length === 0 || items.length >= page.total) return items;
      }
    },
  });
}

/**
 * One model, for its own page.
 *
 * Not "find it in the listing we already have": the page is addressable, so it
 * has to work when the listing was never fetched — a bookmark, a reload, a link
 * pasted into a ticket.
 */
export function useModel(modelId: string | null) {
  const { base, keys } = useScope();
  return useQuery({
    queryKey: keys.model(modelId ?? ""),
    queryFn: () => request<AdminModel>(`${base}/models/${modelId}`),
    enabled: modelId !== null,
    retry: retryUnlessRejected,
  });
}

export function usePrices(
  modelId: string | null,
  query: PageQuery = { limit: MAX_LIMIT },
) {
  const { base, keys } = useScope();
  const search = pageParams(query);
  return useQuery({
    queryKey: pagedKey(keys.prices(modelId ?? ""), search),
    queryFn: () =>
      request<Page<Price>>(`${base}/models/${modelId}/prices?${search}`),
    enabled: modelId !== null,
    ...pagedOptions,
  });
}

export function useGroups(query: PageQuery = { limit: MAX_LIMIT }) {
  const search = pageParams(query);
  return useQuery({
    queryKey: pagedKey(adminKeys.groups, search),
    queryFn: () => request<Page<AdminGroup>>(`/api/admin/groups?${search}`),
    ...pagedOptions,
  });
}

/**
 * Provider catalogue discovery.
 *
 * Not fetched on mount: it calls out to the provider over the network and can be
 * slow or down, and a page that hangs on load because a third party is having a
 * bad day is worse than one with a button on it.
 */
export function useDiscovery(
  providerId: string | null,
  fillMissingPrices = false,
  publicSource: PublicSource = "both",
) {
  const { base, keys } = useScope();
  return useQuery({
    // The fill is part of the key: the same provider answers differently with
    // it on, and a cached answer shown under changed controls is a screen that
    // contradicts itself.
    queryKey: [...keys.discovery, providerId, fillMissingPrices, publicSource],
    queryFn: () =>
      request<CatalogueDiscovery>(
        `${base}/models/discover?provider_id=${encodeURIComponent(providerId ?? "")}` +
          `&fill_missing_prices=${fillMissingPrices}&public_source=${publicSource}`,
      ),
    enabled: providerId !== null,
    retry: false,
    staleTime: 60_000,
  });
}

export interface CreateModelInput {
  name: string;
  upstream_model: string;
  /** Required: a model with no provider cannot be routed (ADR 0027). */
  provider_id: string;
  kind?: ModelKind;
  context_window?: number | null;
  max_output_tokens?: number | null;
  max_input_tokens?: number | null;
  default_reasoning_effort?: string | null;
  /** The efforts the upstream accepts, declared; null = unknown. */
  reasoning_efforts?: string[] | null;
  input_modalities?: string[];
  output_modalities?: string[];
  supported_features?: string[];
}

export function useCreateModel() {
  const { base, keys } = useScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: CreateModelInput) =>
      request<AdminModel>(`${base}/models`, { method: "POST", body: input }),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.models }),
  });
}

/** Every field optional; only what is sent is changed, matching the API. */
export interface ModelUpdateInput {
  is_active?: boolean;
  /** Public access (ADR 0045): any authenticated caller, billed to their own group. */
  is_public?: boolean;
  provider_id?: string;
  kind?: ModelKind;
  display_name?: string | null;
  context_window?: number | null;
  max_output_tokens?: number | null;
  max_input_tokens?: number | null;
  /** The effort the gateway applies when a request names none; null clears it. */
  default_reasoning_effort?: string | null;
  /** The efforts the upstream accepts, declared; null clears it. */
  reasoning_efforts?: string[] | null;
  input_modalities?: string[];
  output_modalities?: string[];
  supported_features?: string[];
}

export function useUpdateModel() {
  const { base, keys } = useScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: { id: string } & ModelUpdateInput) =>
      request<AdminModel>(`${base}/models/${id}`, { method: "PATCH", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.models }),
  });
}

/**
 * Ask a self-hosted server what one of its models supports. A mutation, not a
 * query: it makes the server generate, so it runs when the administrator asks.
 * It writes nothing; the proposal is applied through an ordinary model update.
 */
export function useProbeModel() {
  const { base } = useScope();
  return useMutation({
    mutationFn: (id: string) =>
      request<ModelProbe>(`${base}/models/${id}/probe`, { method: "POST" }),
  });
}

export function useImportModels() {
  const { base, keys } = useScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      providerId,
      models,
      fillMissingPrices = false,
      publicSource = "both",
    }: {
      providerId: string;
      // One entry per ticked row: the upstream id, and — for a row the
      // provider listed and nobody prices — the price typed on the row itself.
      models: ModelImportItem[];
      // Must match what discovery was shown with, or the prices written
      // would not be the prices reviewed.
      fillMissingPrices?: boolean;
      publicSource?: PublicSource;
    }) =>
      request<ModelImportResponse>(
        `${base}/models/import?provider_id=${encodeURIComponent(providerId)}` +
          `&fill_missing_prices=${fillMissingPrices}&public_source=${publicSource}`,
        {
          method: "POST",
          body: {
            // Only what was set: a row nobody retyped or repriced is sent as
            // its upstream id alone, which is what the gateway reads as "as
            // discovered".
            models: models.map((item) => ({
              upstream_model: item.upstream_model,
              ...(item.manual_price ? { manual_price: item.manual_price } : {}),
              ...(item.kind ? { kind: item.kind } : {}),
            })),
          },
        },
      ),
    onSuccess: () => {
      // Both: the catalogue gained rows, and discovery's "available" list lost them.
      client.invalidateQueries({ queryKey: keys.models });
      client.invalidateQueries({ queryKey: keys.discovery });
    },
  });
}

/**
 * Remove a model from the catalogue outright, as opposed to deactivating it.
 *
 * The ledger is built for this: usage rows keep the denormalised model name and
 * their user/group attribution, so past spend stays explainable — what goes is
 * the row, its prices and its grants, which is the decluttering that is the
 * point.
 */
export function useDeleteModel() {
  const { base, keys } = useScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      request<void>(`${base}/models/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      // The provider listing shows model_count, which just changed.
      client.invalidateQueries({ queryKey: keys.models });
      client.invalidateQueries({ queryKey: keys.providers });
    },
  });
}

// -- aliases (ADR 0101) ------------------------------------------------------
//
// Grants are deliberately absent. An alias row uses the same
// `group_model_access` / `user_model_access` / `is_public` as a model, so
// `useModelAccess` and `useUserModelAccess` below drive it unchanged — one
// implementation of "who may use this name" rather than two that drift.

/** Every alias, available or not. Not paged: the gateway returns them as a
 *  plain list, and a deployment has as many aliases as an administrator chose
 *  to write rather than a catalogue's worth. */
export function useAliases(enabled = true) {
  return useQuery({
    enabled,
    queryKey: adminKeys.aliases,
    queryFn: () => request<AdminAlias[]>("/api/admin/aliases"),
  });
}

export function useCreateAlias() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: AliasCreateInput) =>
      request<AdminAlias>("/api/admin/aliases", { method: "POST", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.models }),
  });
}

export interface AliasCreateInput {
  name: string;
  display_name?: string | null;
  description?: string | null;
  /** The ordered route; position is the index (issue P1). */
  targets: AliasTargetInput[];
  route_rule?: string;
  route_sticky_ttl_seconds?: number;
  route_price_input_weight?: number;
  route_price_output_weight?: number;
  route_error_mode?: string | null;
  route_max_attempts?: number | null;
  route_breaker_failures?: number | null;
  route_breaker_cooldown_seconds?: number | null;
  route_breaker_first_byte_seconds?: number | null;
  is_active?: boolean;
  is_public?: boolean;
}

export interface AliasTargetInput {
  model_id: string;
  weight?: number;
}

/** Every field optional; only what is sent is changed, matching the API.
 *  `name` is editable here and not on a model, because a stable name is the
 *  whole point of an alias and nothing foreign-keys it. */
export interface AliasUpdateInput {
  name?: string;
  display_name?: string | null;
  description?: string | null;
  /** Replaces the whole route, in this order. */
  targets?: AliasTargetInput[];
  route_rule?: string;
  route_sticky_ttl_seconds?: number;
  route_price_input_weight?: number;
  route_price_output_weight?: number;
  /** For these five, null clears the override (inherit the deployment default). */
  route_error_mode?: string | null;
  route_max_attempts?: number | null;
  route_breaker_failures?: number | null;
  route_breaker_cooldown_seconds?: number | null;
  route_breaker_first_byte_seconds?: number | null;
  is_active?: boolean;
  is_public?: boolean;
}

/** The deployment-wide defaults for routed aliases. */
export interface RoutingSettings {
  error_mode: string;
  max_attempts: number;
  breaker_failures: number;
  breaker_cooldown_seconds: number;
  breaker_first_byte_seconds: number;
}

export function useRoutingSettings() {
  return useQuery({
    queryKey: [...adminKeys.aliases, "settings"] as const,
    queryFn: () => request<RoutingSettings>("/api/admin/routing/settings"),
  });
}

export function useUpdateRoutingSettings() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: Partial<RoutingSettings>) =>
      request<RoutingSettings>("/api/admin/routing/settings", { method: "PATCH", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.aliases }),
  });
}

export function useUpdateAlias() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...body }: { id: string } & AliasUpdateInput) =>
      request<AdminAlias>(`/api/admin/aliases/${id}`, {
        method: "PATCH",
        body,
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.models }),
  });
}

export function useDeleteAlias() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      request<void>(`/api/admin/aliases/${id}`, { method: "DELETE" }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.models }),
  });
}

// -- access ------------------------------------------------------------------

export function useModelAccess() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      groupId,
      modelId,
      grant,
    }: {
      groupId: string;
      modelId: string;
      grant: boolean;
    }) =>
      request<void>(`/api/admin/groups/${groupId}/models/${modelId}`, {
        method: grant ? "PUT" : "DELETE",
      }),
    // Access is denormalised into both listings, so both are now stale. Returned,
    // so the mutation stays pending until they are fresh and nothing acts on the
    // old answer.
    onSuccess: () =>
      Promise.all([
        client.invalidateQueries({ queryKey: adminKeys.models }),
        client.invalidateQueries({ queryKey: adminKeys.groups }),
      ]),
  });
}

/**
 * Choose the backend a group searches with, or Off (`null`). The server grants
 * the choice and removes the grant of the one it replaces, so models are stale
 * afterwards as well as groups. A refusal is a sentence shown verbatim.
 */
export function useSetGroupSearchBackend() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      groupId,
      modelId,
    }: {
      groupId: string;
      modelId: string | null;
    }) =>
      request<void>(`/api/admin/groups/${groupId}/search-backend`, {
        method: "PUT",
        body: { model_id: modelId },
      }),
    onSuccess: () =>
      Promise.all([
        client.invalidateQueries({ queryKey: adminKeys.models }),
        client.invalidateQueries({ queryKey: adminKeys.groups }),
      ]),
  });
}

/** Personal model grants, unioned with group grants at request time. */
export function useUserModelAccess() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      userId,
      modelId,
      grant,
    }: {
      userId: string;
      modelId: string;
      grant: boolean;
    }) =>
      request<void>(`/api/admin/users/${userId}/models/${modelId}`, {
        method: grant ? "PUT" : "DELETE",
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.models }),
  });
}

// -- pricing -----------------------------------------------------------------

export interface CreatePriceInput {
  modelId: string;
  input_per_mtok: string;
  output_per_mtok: string;
  /**
   * Cache rates, which the API has always accepted and no screen offered.
   *
   * Leaving them out is not neutral: a provider that bills cache reads at a
   * fraction of the input rate is billed here at the *full* input rate, so the
   * invoice and the ledger diverge on exactly the requests the cache was meant
   * to make cheaper. See docs/cache-accounting-findings.md.
   */
  cache_read_per_mtok?: string | null;
  cache_write_per_mtok?: string | null;
  /** Omitted for a token-priced model; the two are not alternatives. */
  per_image?: string | null;
  /** Per image at a given size: `{"1792x1024": "0.08"}`. */
  per_image_by_size?: Record<string, string> | null;
  /** Per megapixel above the first, added to `per_image` for each image. */
  per_extra_megapixel?: string | null;
  per_page?: string | null;
  /** Per minute of audio, for speech-to-text models. */
  per_minute?: string | null;
  /** Per million characters, for text-to-speech models. */
  per_mchar?: string | null;
  /** Per provider-side web search. Per one search, not per thousand. */
  per_search?: string | null;
  effective_from?: string | null;
}

export function useCreatePrice() {
  const { base, keys } = useScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ modelId, ...body }: CreatePriceInput) =>
      request<Price>(`${base}/models/${modelId}/prices`, {
        method: "POST",
        body,
      }),
    onSuccess: (_price, variables) => {
      client.invalidateQueries({
        queryKey: keys.prices(variables.modelId),
      });
      // The catalogue shows each model's current price, which may have changed.
      client.invalidateQueries({ queryKey: keys.models });
    },
  });
}

export interface CreateSearchPriceInput {
  backend: string;
  /** Empty for the backend's own price; a tier name only for an override. */
  tier?: string | null;
  /** Per single request. "0" means billed out of band; it is not "unset". */
  per_request: string;
  /** The billing currency when omitted. */
  currency?: string | null;
  effective_from?: string | null;
}

/** Every search backend's price history, newest first. */
export function useSearchPrices() {
  return useQuery({
    queryKey: pagedKey(
      adminKeys.searchPrices,
      pageParams({ limit: MAX_LIMIT }),
    ),
    queryFn: () =>
      request<Page<SearchPrice>>(
        `/api/admin/search-prices?${pageParams({ limit: MAX_LIMIT })}`,
      ),
    ...pagedOptions,
  });
}

export function useCreateSearchPrice() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: CreateSearchPriceInput) =>
      request<SearchPrice>("/api/admin/search-prices", {
        method: "POST",
        body,
      }),
    onSuccess: () =>
      client.invalidateQueries({ queryKey: adminKeys.searchPrices }),
  });
}

// -- quotas ------------------------------------------------------------------

export function useLimits(query: PageQuery = { limit: MAX_LIMIT }) {
  const search = pageParams(query);
  return useQuery({
    queryKey: pagedKey(adminKeys.limits, search),
    queryFn: () => request<Page<LimitRule>>(`/api/admin/limits?${search}`),
    ...pagedOptions,
    // Consumption moves with traffic, so a quota page left open should not go
    // stale in a way that hides an exhausted budget.
    refetchInterval: 30_000,
  });
}

export function useResets(ruleId: string | null, query: PageQuery = {}) {
  const search = pageParams(query);
  return useQuery({
    queryKey: pagedKey(adminKeys.resets(ruleId ?? ""), search),
    queryFn: () =>
      request<Page<QuotaReset>>(`/api/admin/limits/${ruleId}/resets?${search}`),
    enabled: ruleId !== null,
    ...pagedOptions,
  });
}

export interface CreateLimitInput {
  name: string;
  scope: string;
  scope_id: string | null;
  metric: string;
  window_seconds: number | null;
  period: string | null;
  limit_value: string;
  /** "aggregate", "each_member" (group scope only) or "each_user" (global scope only). */
  applies_to?: string;
  /** User scope only: replaces the global each-user ceiling for that person. */
  overrides_each_user?: boolean;
  /** Count only the requests this provider and/or model serves. */
  provider_id?: string | null;
  model_id?: string | null;
}

export function useCreateLimit() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (input: CreateLimitInput) =>
      request<LimitRule>("/api/admin/limits", { method: "POST", body: input }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.limits }),
  });
}

export function useUpdateLimit() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      ...body
    }: {
      id: string;
      limit_value?: string;
      is_active?: boolean;
    }) =>
      request<LimitRule>(`/api/admin/limits/${id}`, { method: "PATCH", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.limits }),
  });
}

export function useDeleteLimit() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      request<void>(`/api/admin/limits/${id}`, { method: "DELETE" }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.limits }),
  });
}

export function useQuotaHealth() {
  return useQuery({
    queryKey: adminKeys.quotaHealth,
    queryFn: () => request<QuotaHealth>("/api/admin/quota/health"),
  });
}

/** Recompute every active rule's current window from the ledger. */
export function useReconcileQuota() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () =>
      request<QuotaReconcileResult>("/api/admin/quota/reconcile", {
        method: "POST",
      }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: adminKeys.quotaHealth });
      client.invalidateQueries({ queryKey: adminKeys.limits });
    },
  });
}

/**
 * Reset a rule's consumption: the whole rule, or with `userId` one user's
 * consumption of a per-user rule and nobody else's.
 */
export function useResetLimit() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      reason,
      userId,
    }: {
      id: string;
      reason: string;
      userId?: string;
    }) =>
      request<QuotaReset>(`/api/admin/limits/${id}/reset`, {
        method: "POST",
        body: userId ? { reason, user_id: userId } : { reason },
      }),
    onSuccess: (_reset, variables) => {
      client.invalidateQueries({ queryKey: adminKeys.limits });
      client.invalidateQueries({ queryKey: adminKeys.quotaUsage });
      client.invalidateQueries({ queryKey: adminKeys.resets(variables.id) });
      // Deliberately NOT the reports: a reset moves enforcement and leaves the
      // billing figures exactly where they were (ADR 0025). Invalidating them
      // here would imply otherwise to anyone reading this file.
    },
  });
}

/** The Quota usage page: each user's most constrained quota, a page at a time. */
export function useQuotaUsage(query: PageQuery = {}) {
  const search = pageParams(query);
  return useQuery({
    queryKey: pagedKey(adminKeys.quotaUsage, search),
    queryFn: () =>
      request<Page<UserQuotaSummary>>(`/api/admin/quota-usage?${search}`),
    ...pagedOptions,
  });
}

/** Every rule that applies to one user, with their own figure for each. */
export function useUserQuotaUsage(userId: string | null) {
  return useQuery({
    queryKey: [...adminKeys.quotaUsage, "user", userId],
    queryFn: () => request<UserQuotaUsage>(`/api/admin/quota-usage/${userId}`),
    enabled: userId !== null,
  });
}

// -- users -------------------------------------------------------------------

/**
 * Accounts, a page at a time.
 *
 * `enabled` is how the pickers avoid pulling the directory: a dialog that
 * searches for a person passes `false` until something is typed, rather than
 * fetching the first fifty people nobody asked for.
 */
export function useUsers(
  query: PageQuery = { limit: MAX_LIMIT },
  enabled = true,
  status?: UserStatus,
) {
  const search = pageParams(query, status ? { status } : {});
  return useQuery({
    queryKey: status
      ? [...pagedKey(adminKeys.users, search), status]
      : pagedKey(adminKeys.users, search),
    queryFn: () => request<Page<AdminUser>>(`/api/admin/users?${search}`),
    enabled,
    ...pagedOptions,
  });
}

/** The Users page's filter-chip counts (ADR 0095). */
export function useUserStatusCounts() {
  return useQuery({
    queryKey: [...adminKeys.users, "status-counts"],
    queryFn: () => request<UserStatusCounts>("/api/admin/users/status-counts"),
    ...pagedOptions,
  });
}

/** The seen-groups listing: a page, plus the two settings that explain it. */
export interface SeenGroupPage extends Page<SeenGroup> {
  group_import: "manual" | "auto";
  default_group: string;
}

export function useSeenGroups(query: PageQuery, dismissed = false) {
  const search = pageParams(query, dismissed ? { dismissed: "true" } : {});
  return useQuery({
    queryKey: pagedKey(adminKeys.seenGroups, search),
    queryFn: () => request<SeenGroupPage>(`/api/admin/groups/seen?${search}`),
    ...pagedOptions,
  });
}

/** Dismiss or restore one seen name. Dismissing invalidates nothing but the
 * list itself; memberships are not touched (only map does that). */
export function useSeenGroupAction() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      action,
    }: {
      id: string;
      action: "dismiss" | "restore";
    }) =>
      request<void>(`/api/admin/groups/seen/${id}/${action}`, {
        method: "POST",
      }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: adminKeys.groups });
      client.invalidateQueries({ queryKey: adminKeys.users });
    },
  });
}

/** Map one seen name — the one decision: a new group of the same name, a new
 * group under another name, or an existing group. The mapping is a new row on
 * the policy's history, so the policy is invalidated too, beside the groups
 * and the users the carriers' grants may have changed. */
export function useMapSeenGroup() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      target,
      name,
      group_id,
      reason,
    }: {
      id: string;
      target: "new_same_name" | "new_named" | "existing";
      name?: string;
      group_id?: string;
      reason?: string;
    }) =>
      request<SeenGroupImport>(`/api/admin/groups/seen/${id}/map`, {
        method: "POST",
        body: {
          target,
          ...(name !== undefined ? { name } : {}),
          ...(group_id !== undefined ? { group_id } : {}),
          reason: reason ?? "",
        },
      }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: adminKeys.groups });
      client.invalidateQueries({ queryKey: adminKeys.users });
      client.invalidateQueries({ queryKey: adminKeys.oidcPolicy });
    },
  });
}

export function useCreateGroup() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: GroupCreateInput) =>
      request<AdminGroup>("/api/admin/groups", { method: "POST", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.groups }),
  });
}

export function useDeleteGroup() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      request<void>(`/api/admin/groups/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: adminKeys.groups });
      client.invalidateQueries({ queryKey: adminKeys.users });
    },
  });
}

/** Flip a group's capability flags (ADR 0096). The flags take effect at the
 * next decision, so the users listing is re-read: someone's badge may have
 * changed with this one toggle. */
export function useUpdateGroup() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, body }: { id: string; body: GroupUpdateInput }) =>
      request<AdminGroup>(`/api/admin/groups/${id}`, { method: "PATCH", body }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: adminKeys.groups });
      client.invalidateQueries({ queryKey: adminKeys.users });
    },
  });
}

export function useGroupMembers(
  groupId: string | null,
  query: PageQuery = { limit: MAX_LIMIT },
) {
  const search = pageParams(query);
  return useQuery({
    queryKey: pagedKey(adminKeys.groupMembers(groupId ?? "none"), search),
    queryFn: () =>
      request<Page<AdminUser>>(
        `/api/admin/groups/${groupId}/members?${search}`,
      ),
    enabled: groupId !== null,
    ...pagedOptions,
  });
}

export function useAddGroupMember(groupId: string | null) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (userId: string) =>
      request<void>(`/api/admin/groups/${groupId}/members`, {
        method: "POST",
        body: { user_id: userId },
      }),
    onSuccess: () => {
      client.invalidateQueries({
        queryKey: adminKeys.groupMembers(groupId ?? "none"),
      });
      client.invalidateQueries({ queryKey: adminKeys.groups });
      client.invalidateQueries({ queryKey: adminKeys.users });
    },
  });
}

export function useRemoveGroupMember(groupId: string | null) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (userId: string) =>
      request<void>(`/api/admin/groups/${groupId}/members/${userId}`, {
        method: "DELETE",
      }),
    onSuccess: () => {
      client.invalidateQueries({
        queryKey: adminKeys.groupMembers(groupId ?? "none"),
      });
      client.invalidateQueries({ queryKey: adminKeys.groups });
      client.invalidateQueries({ queryKey: adminKeys.users });
    },
  });
}

/**
 * Everything the edit dialog may change, in one PATCH: the flags, and — since
 * the profile editors landed — the three fields the account says about
 * itself. Only the fields that actually changed travel: the gateway records a
 * sent profile field as administrator-edited, which stops sign-in refreshing
 * it from the identity provider, so sending an untouched field would silently
 * detach it from the directory under the guise of "no change".
 */
export function useUpdateUser() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      ...body
    }: {
      id: string;
      is_active?: boolean;
      is_admin?: boolean;
      email?: string | null;
      display_name?: string | null;
      username?: string | null;
    }) =>
      request<AdminUser>(`/api/admin/users/${id}`, { method: "PATCH", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.users }),
  });
}

/** Add user (ADR 0093 §8.1/§8.2), bundled Authelia only. Groups are console
 * groups — manual memberships — never the Authelia file's own, which is
 * always `["users"]` (§8.3). */
export function useCreateBundledUser() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: BundledUserCreateInput) =>
      request<BundledUserCreated>("/api/admin/users", { method: "POST", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.users }),
  });
}

/** Invite a person for a provider that creates no logins (ADR 0095): the
 * answer carries the invite text to copy (and whether mail sent it). */
export function useInviteUser() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: UserCreateInput) =>
      request<InvitedUser>("/api/admin/users", { method: "POST", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.users }),
  });
}

/** Regenerate an invitation's text — which re-issues it (ADR 0095). */
export function useInviteText() {
  return useMutation({
    mutationFn: (userId: string) =>
      request<InviteText>(`/api/admin/users/${userId}/invite-text`, {
        method: "POST",
      }),
  });
}

/** Create sign-in for an existing gateway user with no bundled login yet —
 * the after-switch and after-break-glass case (§8.1). */
export function useCreateBundledSignIn() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ userId, login }: { userId: string; login: string }) =>
      request<BundledUserCreated>(`/api/admin/users/${userId}/sign-in`, {
        method: "POST",
        body: { login },
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.users }),
  });
}

/** Mints a fresh one-time password for the user's bundled login (§8.1). Works
 * with or without SMTP configured — the admin-issued reset is not the self
 * service flow. */
export function useResetBundledPassword() {
  return useMutation({
    mutationFn: (userId: string) =>
      request<{ password: string }>(
        `/api/admin/users/${userId}/reset-password`,
        {
          method: "POST",
        },
      ),
  });
}

/** The Activity list on a user's row: what they did, and what was done to
 * them (`GET /admin/identity-events?user_id=` matches either side). */
export function useIdentityEvents(userId: string | null) {
  return useQuery({
    queryKey: adminKeys.identityEvents(userId ?? "none"),
    queryFn: () =>
      request<Page<IdentityEvent>>(
        `/api/admin/identity-events?${pageParams({ limit: 50 }, { user_id: userId ?? "" })}`,
      ),
    enabled: userId !== null,
    retry: retryUnlessRejected,
  });
}

// -- Settings: email + identity providers (ADR 0051) --------------------------

export function useEmailSettings() {
  return useQuery({
    queryKey: adminKeys.email,
    queryFn: () => request<EmailSettings>("/api/admin/email"),
    retry: retryUnlessRejected,
  });
}

export function useTestEmail() {
  return useMutation({
    mutationFn: (to: string) =>
      request<EmailTestResult>("/api/admin/email/test", {
        method: "POST",
        body: { to },
      }),
  });
}

/** Remove a disabled, unused previous provider. The server re-checks
 * everything the listing's `removable` said and answers 409 if it changed. */
export function useRemoveIdentityProvider() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      request<void>(`/api/admin/identity-providers/${id}`, {
        method: "DELETE",
      }),
    onSuccess: () =>
      client.invalidateQueries({ queryKey: adminKeys.identityProviders }),
  });
}

export function useIdentityProviders() {
  return useQuery({
    queryKey: adminKeys.identityProviders,
    queryFn: () => request<IdentityProvider[]>("/api/admin/identity-providers"),
    retry: retryUnlessRejected,
  });
}

// Creating, editing and deleting a provider row went with those routes (ADR
// 0093 §14): the row is a projection of the environment now, re-seeded at
// every start, so there is nothing left for these to write to.

export function useDeleteUser() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      confirmSharedLoss,
    }: {
      id: string;
      confirmSharedLoss: boolean;
    }) =>
      // An unclaimed invitation is deleted with a 204 and no body.
      request<DeleteUserResult | undefined>(`/api/admin/users/${id}`, {
        method: "DELETE",
        body: { confirm_shared_loss: confirmSharedLoss },
      }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: adminKeys.users });
      client.invalidateQueries({ queryKey: adminKeys.pendingErasures });
    },
  });
}

/** `GET /admin/users/{id}/delete-preview` (ADR 0093 §9.2): shown before the
 * confirmation, verbatim -- the dialog does not summarise or recompute it. */
export function useDeletePreview(userId: string | undefined) {
  return useQuery({
    queryKey: [...adminKeys.users, "delete-preview", userId],
    queryFn: () =>
      request<DeletePreview>(`/api/admin/users/${userId}/delete-preview`),
    enabled: Boolean(userId),
  });
}

/** `GET /admin/erasures/pending` (ADR 0093 §9.3): the Users page's own
 * banner, "N erasures waiting for the chat". Polled, not just fetched once
 * -- the retry loop resolves rows in the background, off-screen, and the
 * banner is meant to reflect that without a manual refresh. */
export function usePendingErasures() {
  return useQuery({
    queryKey: adminKeys.pendingErasures,
    queryFn: () => request<{ pending: number }>("/api/admin/erasures/pending"),
    refetchInterval: 30_000,
  });
}

/** `GET /admin/users/{source}/merge-preview?into=` (ADR 0093 §7.1). Only
 * fetched once both accounts are chosen -- there is nothing to preview
 * before then, and the endpoint itself would 404/400 on a half-made pair. */
export function useMergePreview(
  sourceId: string | undefined,
  targetId: string | undefined,
) {
  return useQuery({
    queryKey: [...adminKeys.users, "merge-preview", sourceId, targetId],
    queryFn: () =>
      request<MergePreview>(
        `/api/admin/users/${sourceId}/merge-preview?into=${encodeURIComponent(targetId ?? "")}`,
      ),
    enabled: Boolean(sourceId && targetId),
  });
}

export function useMergeUser() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ sourceId, ...body }: MergeInput & { sourceId: string }) =>
      request<MergeResult>(`/api/admin/users/${sourceId}/merge`, {
        method: "POST",
        body,
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: adminKeys.users }),
  });
}

// -- identity policy (ADR 0048) ----------------------------------------------

/**
 * The policy in force on the answering worker, plus the newest decision
 * behind it. Re-read after every save: the PUT refreshes its own worker, so a
 * save-then-read sees the change without waiting a poll.
 */
export function useOidcPolicy() {
  return useQuery({
    queryKey: adminKeys.oidcPolicy,
    queryFn: () => request<OidcPolicy>("/api/admin/oidc/policy"),
    retry: retryUnlessRejected,
  });
}

export function useUpdateOidcPolicy() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: OidcPolicyInput) =>
      request<OidcPolicy>("/api/admin/oidc/policy", { method: "PUT", body }),
    onSuccess: () =>
      client.invalidateQueries({ queryKey: adminKeys.oidcPolicy }),
  });
}

/** What saving a group gate or a capability setting would do (ADR 0095, ADR
 * 0096). Fetched on demand — the console asks before saving, not on every
 * render. The groups go as repeated `required_groups` params: a comma inside
 * a name cannot be mistaken for a separator. */
export interface PolicyPreviewQuery {
  join_mode?: string;
  required_groups?: string[];
  /** ADR 0096 (amended): preview a bulk flip; both fields together. */
  bulk_capability?:
    "code_agents" | "api_keys" | "local_connectors" | "byok" | "console";
  bulk_value?: boolean;
}

export function usePolicyPreview() {
  return useMutation({
    mutationFn: (query: PolicyPreviewQuery) => {
      const params = new URLSearchParams();
      if (query.join_mode !== undefined)
        params.set("join_mode", query.join_mode);
      for (const group of query.required_groups ?? [])
        params.append("required_groups", group);
      if (query.bulk_capability !== undefined)
        params.set("bulk_capability", query.bulk_capability);
      if (query.bulk_value !== undefined)
        params.set("bulk_value", String(query.bulk_value));
      return request<OidcPolicyPreview>(
        `/api/admin/oidc/policy/preview?${params.toString()}`,
      );
    },
  });
}

/** Turn a capability on or off for every group, in one transaction (ADR 0096,
 * amended). Applied from Settings, after the preview's confirm. */
export function useBulkGroupCapabilities() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: GroupCapabilityBulkInput) =>
      request<{ updated: number }>("/api/admin/groups/capabilities", {
        method: "POST",
        body,
      }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: adminKeys.groups });
      client.invalidateQueries({ queryKey: adminKeys.users });
      client.invalidateQueries({ queryKey: adminKeys.oidcPolicy });
    },
  });
}

// -- reporting ---------------------------------------------------------------

export interface ReportQuery {
  period: string;
  groupBy: string;
  /** A second key for each row, for the daily charts (`groupBy: "day"`). */
  splitBy?: string;
  groupId?: string;
  userId?: string;
  model?: string;
}

export function reportQueryString(query: ReportQuery): string {
  const params = new URLSearchParams();
  if (query.period) params.set("period", query.period);
  params.set("group_by", query.groupBy);
  if (query.splitBy) params.set("split_by", query.splitBy);
  if (query.groupId) params.set("group_id", query.groupId);
  if (query.userId) params.set("user_id", query.userId);
  if (query.model) params.set("model", query.model);
  return params.toString();
}

export function useAdminReport(query: ReportQuery) {
  const search = reportQueryString(query);
  return useQuery({
    queryKey: adminKeys.report(search),
    queryFn: () => request<UsageReport>(`/api/admin/reports/usage?${search}`),
    retry: retryUnlessRejected,
  });
}

// --- directory sync, SCIM and the bundled Authelia's users (ADR 0088) -------

export function useSyncRuns(providerId: string, enabled = true) {
  return useQuery({
    queryKey: adminKeys.syncRuns(providerId),
    queryFn: () =>
      request<SyncRun[]>(
        `/api/admin/identity-providers/${providerId}/sync/runs`,
      ),
    enabled,
    retry: retryUnlessRejected,
  });
}

export function useDirectory(providerId: string, enabled = true) {
  return useQuery({
    queryKey: adminKeys.directory(providerId),
    queryFn: () =>
      request<DirectoryPerson[]>(
        `/api/admin/identity-providers/${providerId}/directory`,
      ),
    enabled,
    retry: retryUnlessRejected,
  });
}

/**
 * Directory sync: the one console-owned corner of a provider row left (ADR
 * 0093 §14) — adapter, poll interval, credentials. `config` omitted leaves
 * stored credentials alone; an explicit `{}` clears them.
 */
export function useSetSyncConfig() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      ...body
    }: {
      id: string;
      sync_adapter?: SyncAdapter;
      sync_interval_minutes?: number;
      config?: Record<string, string>;
    }) =>
      request<{
        has_config: boolean;
        sync_adapter: SyncAdapter;
        sync_interval_minutes: number;
      }>(`/api/admin/identity-providers/${id}/sync-config`, {
        method: "PUT",
        body,
      }),
    onSuccess: () =>
      client.invalidateQueries({ queryKey: adminKeys.identityProviders }),
  });
}

export function useTestSync() {
  return useMutation({
    mutationFn: (id: string) =>
      request<{
        total: number;
        sample: {
          username: string | null;
          email: string | null;
          groups: string[];
          active: boolean;
        }[];
      }>(`/api/admin/identity-providers/${id}/sync/test`, { method: "POST" }),
  });
}

export function useRunSync() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      dryRun,
      force,
    }: {
      id: string;
      dryRun: boolean;
      force?: boolean;
    }) =>
      request<{ run: SyncRun; confirmed: boolean }>(
        `/api/admin/identity-providers/${id}/sync`,
        {
          method: "POST",
          body: { dry_run: dryRun, force: force ?? false },
        },
      ),
    onSuccess: (_result, { id }) => {
      client.invalidateQueries({ queryKey: adminKeys.syncRuns(id) });
      client.invalidateQueries({ queryKey: adminKeys.directory(id) });
      client.invalidateQueries({ queryKey: adminKeys.users });
    },
  });
}

export function useConfirmSync() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      request<{ confirmed: boolean }>(
        `/api/admin/identity-providers/${id}/sync/confirm`,
        {
          method: "POST",
        },
      ),
    onSuccess: () =>
      client.invalidateQueries({ queryKey: adminKeys.identityProviders }),
  });
}

export function usePreassignGroups() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      entryId,
      groups,
    }: {
      id: string;
      entryId: string;
      groups: string[];
    }) =>
      request<{ preassigned_groups: string[] }>(
        `/api/admin/identity-providers/${id}/directory/${entryId}/preassigned`,
        { method: "PUT", body: { groups } },
      ),
    onSuccess: (_result, { id }) =>
      client.invalidateQueries({ queryKey: adminKeys.directory(id) }),
  });
}

export function useMintScimToken() {
  return useMutation({
    mutationFn: (id: string) =>
      request<{ token: string; endpoint: string }>(
        `/api/admin/identity-providers/${id}/scim-token`,
        {
          method: "POST",
        },
      ),
  });
}

// The People dialog these once served is removed (ADR 0093 §14, correction
// 7); the routes stay for stage (b) to build the Users-page replacement
// against.

// -- private providers and models (BYOK), the administrators' view -----------

/** Every user's private providers: owner, host, usage; never a credential. */
export function useByokProviders(query: PageQuery = { limit: 50 }) {
  const search = pageParams(query);
  return useQuery({
    queryKey: pagedKey(adminKeys.byokProviders, search),
    queryFn: () =>
      request<Page<ByokProvider>>(`/api/admin/byok/providers?${search}`),
    ...pagedOptions,
  });
}

export function useByokModels(query: PageQuery = { limit: 50 }) {
  const search = pageParams(query);
  return useQuery({
    queryKey: pagedKey(adminKeys.byokModels, search),
    queryFn: () => request<Page<ByokModel>>(`/api/admin/byok/models?${search}`),
    ...pagedOptions,
  });
}

/**
 * Hold or release one private provider or model. A hold is the administrator's
 * own flag, separate from the owner's switch, so the owner cannot undo it.
 */
export function useByokHold() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      target,
      id,
      hold,
    }: {
      target: "providers" | "models";
      id: string;
      hold: boolean;
    }) =>
      request<ByokProvider | ByokModel>(
        `/api/admin/byok/${target}/${id}/${hold ? "disable" : "enable"}`,
        { method: "POST" },
      ),
    onSuccess: () => {
      // A held provider stops its models too, and the listings count both.
      client.invalidateQueries({ queryKey: adminKeys.byokProviders });
      client.invalidateQueries({ queryKey: adminKeys.byokModels });
    },
  });
}
