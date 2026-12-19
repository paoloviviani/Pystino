import type { LimitRule } from "./types";

/** At or past the cap: the next request against this rule is refused. */
export function exhausted(rule: LimitRule): boolean {
  if (rule.current_value === null) return false;
  return Number(rule.current_value) >= Number(rule.limit_value);
}

/** Within a fifth of the cap. */
export function nearLimit(rule: LimitRule): boolean {
  if (rule.current_value === null) return false;
  const limit = Number(rule.limit_value);
  return limit > 0 && Number(rule.current_value) / limit >= 0.8;
}
