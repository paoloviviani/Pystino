import type { Price } from "./types";

/**
 * Which rates the gateway bills for each kind of model: the one definition the
 * price form and the price history both read. It mirrors what `create_price`
 * demands (`_missing_price_rates` in the gateway) and what
 * `accounting/cost.py` multiplies; a rate the kind is never billed by is not
 * offered at all.
 */
export type PriceField =
  | "input_per_mtok"
  | "output_per_mtok"
  | "cache_read_per_mtok"
  | "cache_write_per_mtok"
  | "per_search"
  | "per_page"
  | "per_minute"
  | "per_mchar"
  | "per_image"
  | "per_image_by_size"
  | "per_extra_megapixel";

export interface PriceForm {
  /** Always shown in the form, and always a column of the history. */
  fields: readonly PriceField[];
  /** The other way to price the model, by token: folded away in the form. */
  byToken: readonly PriceField[];
  /** For a kind priced in a unit of its own or by token: which is which. */
  choice?: { units: readonly PriceField[]; tokens: readonly PriceField[] };
  /** Whether what is typed is enough to add the price. */
  complete: (has: (field: PriceField) => boolean) => boolean;
}

const IN = "input_per_mtok";
const OUT = "output_per_mtok";
const CACHE = ["cache_read_per_mtok", "cache_write_per_mtok"] as const;

const bothTokens: PriceForm["complete"] = (has) => has(IN) && has(OUT);
const noTokens: PriceForm["complete"] = (has) => !has(IN) && !has(OUT);

/** Chat, and any kind this console does not know yet. */
const CHAT: PriceForm = {
  fields: [IN, OUT, ...CACHE, "per_search"],
  byToken: [],
  complete: bothTokens,
};

const FORMS: Record<string, PriceForm> = {
  chat: CHAT,
  decision: { fields: [IN, OUT, ...CACHE], byToken: [], complete: bothTokens },
  embedding: { fields: [IN, ...CACHE], byToken: [], complete: (has) => has(IN) },
  rerank: { fields: [IN], byToken: [], complete: (has) => has(IN) },
  ocr: { fields: ["per_page"], byToken: [], complete: (has) => has("per_page") },
  transcription: {
    fields: ["per_minute"],
    byToken: [IN, OUT],
    choice: { units: ["per_minute"], tokens: [IN, OUT] },
    complete: (has) => (has("per_minute") && noTokens(has)) || bothTokens(has),
  },
  speech: {
    fields: ["per_mchar", IN],
    byToken: [],
    choice: { units: ["per_mchar"], tokens: [IN] },
    complete: (has) => has("per_mchar") || has(IN),
  },
  image: {
    fields: ["per_image", "per_image_by_size", "per_extra_megapixel"],
    byToken: [IN, OUT, "cache_read_per_mtok"],
    choice: {
      units: ["per_image", "per_image_by_size", "per_extra_megapixel"],
      tokens: [IN, OUT, "cache_read_per_mtok"],
    },
    complete: (has) =>
      bothTokens(has) || ((has("per_image") || has("per_image_by_size")) && noTokens(has)),
  },
  search: { fields: ["per_search"], byToken: [], complete: (has) => has("per_search") },
};

/**
 * The token rates, which the gateway bills from whatever usage a provider
 * reports, on any route that reads a reply's usage. OCR is metered on pages and
 * a search on requests: neither ever counts a token. The other units are only
 * counted by their own kind's route.
 */
const TOKEN_RATES: readonly PriceField[] = [IN, OUT, ...CACHE];
const NEVER_COUNTS_TOKENS = new Set(["ocr", "search"]);

/**
 * The form for a kind. With the model's current price, a token rate it charges
 * that the kind does not usually take is offered too, beside the other token
 * rates: a new price replaces the whole old one, and would drop it unseen.
 */
export function priceForm(kind: string, current?: Price): PriceForm {
  const form = FORMS[kind] ?? CHAT;
  if (!current || NEVER_COUNTS_TOKENS.has(kind)) return form;
  const extra = TOKEN_RATES.filter(
    (field) =>
      !form.fields.includes(field) &&
      !form.byToken.includes(field) &&
      nonzero(current, field),
  );
  if (extra.length === 0) return form;
  return form.byToken.length > 0
    ? { ...form, byToken: [...form.byToken, ...extra] }
    : { ...form, fields: [...form.fields, ...extra] };
}

/** A rate as the form writes it: per-size rates as `size=rate` pairs. */
function written(price: Price, field: PriceField): string {
  if (field === "per_image_by_size") {
    return Object.entries(price.per_image_by_size ?? {})
      .map(([size, rate]) => `${size}=${rate}`)
      .join(", ");
  }
  return price[field] ?? "";
}

function nonzero(price: Price, field: PriceField): boolean {
  if (field === "per_image_by_size") {
    return Object.values(price.per_image_by_size ?? {}).some((rate) => Number(rate) !== 0);
  }
  const value = price[field];
  return value != null && value !== "" && Number(value) !== 0;
}

/**
 * The current price as the form's starting values, for the fields this kind
 * shows. A price stores a zero for whatever it is not priced by, and copying
 * that zero would turn a price by the minute into a half-typed price by token
 * (or the other way round), so the unused side's zeros come out blank.
 */
export function copiedRates(kind: string, price: Price): Partial<Record<PriceField, string>> {
  const { fields, byToken, choice } = priceForm(kind, price);
  const copy: Partial<Record<PriceField, string>> = {};
  for (const field of new Set([...fields, ...byToken])) copy[field] = written(price, field);
  if (choice) {
    const byTheToken = choice.tokens.some((field) => nonzero(price, field));
    const hasUnit = choice.units.some((field) => written(price, field) !== "");
    const unused = byTheToken ? choice.units : hasUnit ? choice.tokens : [];
    for (const field of unused) if (!nonzero(price, field)) copy[field] = "";
  }
  return copy;
}

export type PriceColumn =
  | "input"
  | "output"
  | "cache"
  | "image"
  | "page"
  | "minute"
  | "mchar"
  | "search";

const COLUMN_OF: Record<PriceField, PriceColumn> = {
  input_per_mtok: "input",
  output_per_mtok: "output",
  cache_read_per_mtok: "cache",
  cache_write_per_mtok: "cache",
  per_search: "search",
  per_page: "page",
  per_minute: "minute",
  per_mchar: "mchar",
  per_image: "image",
  per_image_by_size: "image",
  per_extra_megapixel: "image",
};

/**
 * The rate columns of a model's price history: the ones its kind is billed by,
 * and any other holding a nonzero rate in some row, so that changing a model's
 * kind never hides what it was charged before.
 */
export function priceColumns(kind: string, rows: readonly Price[]): Set<PriceColumn> {
  const columns = new Set(priceForm(kind).fields.map((field) => COLUMN_OF[field]));
  for (const field of Object.keys(COLUMN_OF) as PriceField[]) {
    if (rows.some((row) => nonzero(row, field))) columns.add(COLUMN_OF[field]);
  }
  return columns;
}
