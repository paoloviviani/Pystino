/**
 * What a quota metric is counted in, for the screens that print the unit.
 *
 * The metric's own name is what the API sends and is left as it arrives; only
 * the unit a person reads is the console's word.
 *
 * Shared rather than duplicated, because two screens print it — the admin
 * quota list and a person's own limits on the Quotas page — and a metric named
 * one way in one place and another way beside it is how an operator ends up
 * believing they are two different ceilings.
 *
 * Only metrics whose column name is not a readable unit need an entry;
 * `unitFor` falls back to the metric itself, so a metric added to the API
 * without being added here reads awkwardly rather than disappearing.
 */
import { m } from "../paraglide/messages.js";

const METRIC_UNITS: Record<string, () => string> = {
  // A count of calls to our own web-search backends. Worth spelling out on
  // every screen it appears on that this bounds *volume, not spend*: the
  // backends' per-request prices differ by more than ten times between tiers,
  // so a search budget says nothing about what the searches cost.
  own_search_requests: m["quota_metric.unit.own_search_requests"],
};

export function unitFor(metric: string): string {
  // A message function, not a string: this table is built once, at import, and
  // a metric's unit is printed beside figures, not on its own.
  return METRIC_UNITS[metric]?.() ?? metric;
}
