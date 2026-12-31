import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, request } from "./api";
import { MAX_LIMIT, type Page, pageParams } from "./paging";
import type {
  ApiKey,
  ChangePasswordInput,
  LimitRule,
  Me,
  MintedApiKey,
  MyLimit,
  MyLimitProviders,
  MyNotificationThresholdsInput,
  SetDefaultBillingGroupInput,
  UsageReport,
} from "./types";

/**
 * Query keys, in one place.
 *
 * A key typed inline at the call site is a cache entry nothing else can
 * invalidate, and the resulting bug — a mutation that succeeds while the screen
 * keeps showing the old number — looks like a backend problem.
 */
export const keys = {
  me: ["me"] as const,
  myKeys: ["me", "keys"] as const,
  myReport: (period: string, groupBy: string, splitBy: string, ownKeys = false) =>
    ["me", "report", period, groupBy, splitBy, ownKeys] as const,
  myLimits: ["me", "limits"] as const,
  keyLimits: ["me", "key-limits"] as const,
  myLimitProviders: ["me", "limit-providers"] as const,
};

/**
 * Retry policy: never retry a request the server rejected.
 *
 * Any 4xx means *this request* was wrong — an expired session, a period the API
 * cannot parse, a scope the caller may not read. Sending it again produces the
 * same answer, so the default three retries only delay the message the reader
 * needs by several seconds. Retries are for 5xx and for the network dropping,
 * which are the failures that might not happen twice.
 */
function retryUnlessRejected(failureCount: number, error: unknown): boolean {
  if (error instanceof ApiError && error.status < 500) return false;
  return failureCount < 2;
}

export function useMe() {
  return useQuery({
    queryKey: keys.me,
    queryFn: () => request<Me>("/api/me"),
    retry: retryUnlessRejected,
    // Identity and group membership change on human timescales, and every
    // screen reads them. Refetching on each mount would be a request per
    // navigation for a value that has not moved.
    staleTime: 5 * 60_000,
  });
}

/**
 * Whether this gateway serves a chat (`GATEWAY_CHAT__ENABLED`). Code agents and
 * local connectors are chat concepts, so their controls render only when true.
 * False while the identity loads: a control that appears is better than one
 * that flashes and goes.
 */
export function useChatEnabled(): boolean {
  return useMe().data?.chat_enabled === true;
}

/**
 * `ownKeys` asks for the usage on the caller's own providers instead (bring
 * your own key). The two are never one figure: by default that usage is left
 * out, because it is not what their quotas and groups are charged.
 */
export function useMyReport(
  period: string,
  groupBy: string,
  splitBy = "",
  ownKeys = false,
  enabled = true,
) {
  const query = period ? `period=${encodeURIComponent(period)}&` : "";
  const split = splitBy ? `&split_by=${encodeURIComponent(splitBy)}` : "";
  const own = ownKeys ? "&own_keys=true" : "";
  return useQuery({
    queryKey: keys.myReport(period, groupBy, splitBy, ownKeys),
    queryFn: () =>
      request<UsageReport>(
        `/api/me/reports/usage?${query}group_by=${encodeURIComponent(groupBy)}${split}${own}`,
      ),
    enabled,
    retry: retryUnlessRejected,
  });
}

export function useMyKeys() {
  // One person's keys, so the whole set fits in a page and the API keys page does
  // not need a pager. It still reads the envelope, because the endpoint
  // returns one.
  const search = pageParams({ limit: MAX_LIMIT });
  return useQuery({
    queryKey: [...keys.myKeys, search],
    queryFn: () => request<Page<ApiKey>>(`/api/me/keys?${search}`),
    retry: retryUnlessRejected,
  });
}

export interface MintKeyInput {
  name: string;
  /** Omitted means "resolve the user's default group at request time". */
  billing_group_id?: string | null;
  expires_in_days?: number | null;
}

/**
 * Mint a key.
 *
 * The response carries the only copy of the secret that will ever exist, so it
 * is returned to the caller rather than swallowed — and deliberately **not**
 * written into the query cache. A cached secret would survive in memory for as
 * long as the tab is open and could be re-rendered by any later read of the
 * key list, which is exactly the "shown once" promise broken quietly.
 */
export function useMintKey() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: MintKeyInput) =>
      request<MintedApiKey>("/api/me/keys", { method: "POST", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.myKeys }),
  });
}

/**
 * Revoke one. The softer of the two ways to kill a key: it stops working but
 * stays on the list with its name and last-used date, which is the audit trail.
 * Deleting is useDeleteKey.
 */
export function useRevokeKey() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => request<ApiKey>(`/api/me/keys/${id}`, { method: "DELETE" }),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.myKeys }),
  });
}

/**
 * Delete one outright, revoked or not — the pruning a list of dead keys needs.
 *
 * The ledger does not suffer: usage rows carry the user and group ids of their
 * own and keep them, so historical spend stays attributed. What is lost is the
 * per-key label in the "by API key" breakdown for rows from before the
 * deletion, which is inherent to removing the key and what the person
 * confirming is choosing.
 */
export function useDeleteKey() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => request<void>(`/api/me/keys/${id}/permanent`, { method: "DELETE" }),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.myKeys }),
  });
}


// -- quotas ------------------------------------------------------------------

/**
 * The quota rules that apply to the person signed in, with what each has used.
 *
 * Its own endpoint, not the admin listing filtered here: that would mean a
 * non-admin's browser receiving every budget in the deployment and merely
 * choosing not to draw them.
 *
 * Polled while the tab is open. A quota is the number a person checks *because*
 * it moves, and one that refreshes only on navigation is the number they were
 * trying not to have to trust.
 */

/**
 * Choose the account's own default billing group, from its own groups.
 *
 * `PUT /api/me/default-billing-group` refuses a group the caller does not
 * belong to (ADR 0061's membership re-check, applied here too), so the picker
 * this feeds needs no server round trip to validate its options first — it
 * offers exactly `me.groups` and lets the server be the last word.
 */
export function useSetDefaultBillingGroup() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: SetDefaultBillingGroupInput) =>
      request<Me>("/api/me/default-billing-group", { method: "PUT", body }),
    onSuccess: (me) => client.setQueryData(keys.me, me),
  });
}

export function useChangePassword() {
  return useMutation({
    mutationFn: (body: ChangePasswordInput) =>
      request<void>("/api/me/password", { method: "POST", body }),
    // The variables are passwords: nothing is kept once the dialog lets go.
    gcTime: 0,
  });
}

export function useSetNotificationThresholds() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ ruleId, thresholds }: MyNotificationThresholdsInput & { ruleId: string }) =>
      request<void>(`/api/me/limits/${ruleId}/notifications`, {
        method: "PUT",
        body: { thresholds },
      }),
    onSuccess: () => client.invalidateQueries({ queryKey: keys.myLimits }),
  });
}

export function useMyLimits() {
  return useQuery({
    queryKey: keys.myLimits,
    queryFn: () => request<Page<MyLimit>>(`/api/me/limits?${pageParams({ limit: MAX_LIMIT })}`),
    retry: retryUnlessRejected,
    refetchInterval: 60_000,
  });
}

// -- quotas users set on themselves (ADR 0148) --------------------------------

export interface CreateMyLimitInput {
  name: string;
  api_key_id?: string | null;
  model_name?: string | null;
  provider_id?: string | null;
  metric: "requests" | "tokens" | "cost" | "own_search_requests";
  window_seconds?: number | null;
  period?: "day" | "week" | "month" | "quarter" | "year" | null;
  limit_value: string;
}

/** The providers the user can name in a quota of their own. */
export function useMyLimitProviders(enabled: boolean) {
  return useQuery({
    queryKey: keys.myLimitProviders,
    queryFn: () => request<MyLimitProviders>("/api/me/limits/providers"),
    enabled,
    // Read again each time the form opens: the user may just have added a
    // provider of their own, or lost one.
    staleTime: 0,
    retry: retryUnlessRejected,
  });
}

export function useCreateMyLimit() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: CreateMyLimitInput) =>
      request<unknown>("/api/me/limits", { method: "POST", body }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: keys.myLimits });
      client.invalidateQueries({ queryKey: keys.keyLimits });
    },
  });
}

export function useUpdateMyLimit() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ ruleId, limit_value }: { ruleId: string; limit_value: string }) =>
      request<unknown>(`/api/me/limits/${ruleId}`, { method: "PATCH", body: { limit_value } }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: keys.myLimits });
      client.invalidateQueries({ queryKey: keys.keyLimits });
    },
  });
}

export function useDeleteMyLimit() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (ruleId: string) => request<void>(`/api/me/limits/${ruleId}`, { method: "DELETE" }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: keys.myLimits });
      client.invalidateQueries({ queryKey: keys.keyLimits });
    },
  });
}

export function useKeyLimits(keyId: string | null) {
  return useQuery({
    queryKey: [...keys.keyLimits, keyId],
    queryFn: () =>
      request<Page<LimitRule>>(
        `/api/me/keys/${keyId}/limits?${pageParams({ limit: MAX_LIMIT })}`,
      ),
    enabled: keyId !== null,
    retry: retryUnlessRejected,
  });
}
