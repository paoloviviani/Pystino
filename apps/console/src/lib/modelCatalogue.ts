import type { AdminAlias, AdminModel, AdminProvider, ModelKind, Price } from "./types";

/**
 * What the Models screen shows, worked out from what the API sends.
 *
 * Kept out of the component so the rules that matter to money (what counts as
 * "no price", when a zero is honest) are plain functions a test can state, and
 * so the screen is only layout.
 */

/** The kinds the console names, in the order a deployment touches them. */
/** Search tiers have their own screen (ADR 0071), so the kind is not a tab. */
type CatalogueKind = Exclude<ModelKind, "search">;

export const KIND_ORDER: CatalogueKind[] = [
  "chat",
  "embedding",
  "rerank",
  "ocr",
  "transcription",
  "speech",
  "decision",
  "image",
];

/**
 * A kind as the server names it. Known ones have a title and a unit; one the
 * console has never heard of still gets its own tab, named as the server
 * names it, so a model never renders nowhere.
 */
export type KindTab = CatalogueKind | (string & {});

/** What a kind is priced in, which decides the price column(s). */
export type PriceUnit = "chat" | "mtok" | "minute" | "page" | "image" | "speech";

export function unitOf(kind: KindTab): PriceUnit {
  switch (kind) {
    case "embedding":
    case "rerank":
    case "decision":
      return "mtok";
    case "transcription":
      return "minute";
    case "speech":
      // Per million characters or per million tokens, row by row.
      return "speech";
    case "ocr":
      return "page";
    case "image":
      return "image";
    default:
      return "chat";
  }
}

export type ModelStatus = "active" | "needs_price" | "provider_off" | "inactive";

/** One table row: a served model, or an alias shown beside what it serves. */
export interface CatalogueRow {
  key: string;
  /** The page that edits it. */
  href: string;
  name: string;
  displayName: string | null;
  kind: KindTab;
  providerKey: string;
  providerName: string;
  /** Present for a model, and for an alias whose target is on this page. */
  model: AdminModel | null;
  /** Set on an alias row: what it points at, for "alias → target (provider)". */
  alias: { target: string; provider: string | null; more: number } | null;
  price: Price | null;
  selfHosted: boolean;
  providerActive: boolean;
  active: boolean;
  isPublic: boolean;
  groups: number;
  users: number;
  /** An alias the gateway itself reports as unable to serve. */
  aliasBlocked: "provider_off" | "inactive" | null;
}

export function kindTabOf(kind: string): KindTab {
  return kind;
}

export const ALIAS_GROUP_KEY = "\u0000aliases";

/**
 * Models and aliases as rows. An alias sits in the provider group of the model
 * it serves (its first target) so the table answers "what do I run on this
 * provider"; one whose target is not on this page is grouped apart rather than
 * dropped.
 */
export function buildRows(
  models: AdminModel[],
  aliases: AdminAlias[],
  modelsPath: string,
  aliasPath: string,
): CatalogueRow[] {
  const byId = new Map(models.map((model) => [model.id, model]));
  const rows: CatalogueRow[] = models.map((model) => ({
    key: model.id,
    href: `${modelsPath}/${model.id}`,
    name: model.name,
    displayName: model.display_name,
    kind: kindTabOf(model.kind),
    providerKey: model.provider_id,
    providerName: model.provider_name,
    model,
    alias: null,
    price: model.current_price,
    selfHosted: model.provider_self_hosted,
    providerActive: model.provider_is_active,
    active: model.is_active,
    isPublic: model.is_public,
    groups: model.granted_to.length,
    users: model.granted_to_users.length,
    aliasBlocked: null,
  }));
  for (const alias of aliases) {
    const first = alias.target ?? alias.targets[0] ?? null;
    const target = first ? byId.get(first.id) : undefined;
    const blocked =
      alias.unavailable_reason === "target_provider_inactive"
        ? "provider_off"
        : alias.unavailable_reason
          ? "inactive"
          : null;
    rows.push({
      key: `alias:${alias.id}`,
      href: aliasPath,
      name: alias.name,
      displayName: alias.display_name,
      kind: kindTabOf(alias.kind),
      providerKey: target?.provider_id ?? ALIAS_GROUP_KEY,
      providerName: target?.provider_name ?? "",
      model: target ?? null,
      alias: {
        target: first?.name ?? "",
        provider: target?.provider_name ?? null,
        more: Math.max(0, alias.targets.length - 1),
      },
      price: target?.current_price ?? null,
      selfHosted: target?.provider_self_hosted ?? false,
      providerActive: target?.provider_is_active ?? true,
      active: alias.is_active,
      isPublic: alias.is_public,
      groups: alias.granted_to.length,
      users: alias.granted_to_users.length,
      aliasBlocked: blocked,
    });
  }
  return rows;
}

const isZero = (value: string | null | undefined) => value == null || Number(value) === 0;

/**
 * The rate this kind is priced in, or null when there is none to show.
 *
 * "None" is the dangerous case: an unpriced model serves and records a cost of
 * zero. A price row that exists but lacks the rate this kind is metered on
 * (a transcription model with only a token price) is none too, since the
 * request would be billed on a number nobody set.
 */
export interface Rates {
  /** chat: input then output; every other kind uses `primary`. */
  primary: string | null;
  secondary: string | null;
  /** Image models priced per token rather than per image. */
  perToken: boolean;
  /** A speech model priced by the character: `primary` is that rate, and
   * `secondary` the input token rate charged beside it, if any. */
  perCharacter?: boolean;
}

/**
 * The rates ratesFor reads: what a stored price (`Price`) and a discovered
 * model (`DiscoveredModel`) have in common, so the Models screen and the
 * discovery dialog price a model by one rule and cannot disagree.
 */
export interface RateSource {
  input_per_mtok?: string | null;
  output_per_mtok?: string | null;
  cache_read_per_mtok?: string | null;
  cache_write_per_mtok?: string | null;
  per_minute?: string | null;
  per_mchar?: string | null;
  per_page?: string | null;
  per_image?: string | null;
  per_image_by_size?: Record<string, string> | null;
  per_extra_megapixel?: string | null;
  per_search?: string | null;
}

export function ratesFor(kind: KindTab, price: RateSource | null, selfHosted = false): Rates {
  const none: Rates = { primary: null, secondary: null, perToken: false };
  if (!price) return none;
  const input = price.input_per_mtok ?? null;
  const output = price.output_per_mtok ?? null;
  switch (unitOf(kind)) {
    case "chat":
      return { primary: input, secondary: output, perToken: false };
    case "mtok":
      return { primary: input, secondary: null, perToken: false };
    case "minute":
      return { ...none, primary: price.per_minute ?? null };
    case "speech": {
      // Priced by either rate, as the gateway judges it (`model_status`). Both
      // set means both are charged.
      const token = !isZero(input) ? input : null;
      // A zero left beside a token rate (a self-hosted server's blank unit) is
      // not a price by the character.
      if (price.per_mchar != null && !(isZero(price.per_mchar) && token !== null)) {
        return { primary: price.per_mchar, secondary: token, perToken: false, perCharacter: true };
      }
      return { ...none, primary: token ?? (selfHosted ? (input ?? "0") : null) };
    }
    case "page":
      return { ...none, primary: price.per_page ?? null };
    case "image": {
      const sized = Object.values(price.per_image_by_size ?? {}).find((v) => !isZero(v));
      if (price.per_image != null && !isZero(price.per_image)) {
        return { ...none, primary: price.per_image };
      }
      if (sized !== undefined) return { ...none, primary: sized };
      // Priced per token (OpenAI's newer image models).
      if (!isZero(input) || !isZero(output)) {
        return { primary: input, secondary: output, perToken: true };
      }
      // Set to zero, by hand or by discovery (Cortecs' stable-diffusion-xl,
      // which it gives away): a price. After the token rates, so that a zero left beside
      // them does not hide what is charged.
      const stated = price.per_image ?? Object.values(price.per_image_by_size ?? {})[0];
      if (stated !== undefined) return { ...none, primary: stated };
      // A token price of 0/0 and no per-image rate is a leftover import that
      // generates pictures for nothing, not a free model: "no price" — unless
      // the provider is the owner's own machine, where zero is the true cost.
      return selfHosted ? { ...none, primary: "0" } : none;
    }
  }
}

/**
 * Whether a discovered price quoted for one kind can bill a model set to
 * *kind*: the twin of the gateway's `price_fits_kind` (`model_status.py`),
 * which decides at import. `source.kind` is what discovery found, so what the
 * price was quoted for.
 */
export function priceFitsKind(
  kind: KindTab,
  source: RateSource & { kind: KindTab },
  selfHosted = false,
): boolean {
  if (selfHosted) return true;
  switch (kind) {
    case "transcription":
      return source.per_minute != null;
    case "ocr":
      return source.per_page != null;
    case "image":
      return (
        source.per_image != null ||
        !isZero(source.input_per_mtok) ||
        !isZero(source.output_per_mtok)
      );
    case "speech":
      return (
        source.per_mchar != null ||
        (!isZero(source.input_per_mtok) && isZero(source.output_per_mtok))
      );
    case "embedding":
    case "rerank":
      return ["chat", "decision", "embedding", "rerank"].includes(source.kind);
    case "chat":
    case "decision":
      return (
        source.kind === "chat" || source.kind === "decision" || !isZero(source.output_per_mtok)
      );
    default:
      return true;
  }
}

/** One labelled figure of a model's price line. `key` names the label (and so
 * the unit); `size` is set only on a per-size image rate. */
export interface PricePart {
  key:
    | "in"
    | "out"
    | "cache_read"
    | "cache_write"
    | "minute"
    | "mchar"
    | "page"
    | "image"
    | "image_size"
    | "extra_megapixel"
    | "request";
  amount: string;
  size?: string;
}

/**
 * Every rate a model is metered on, in the order a reader wants them, worked
 * out with `ratesFor` so that "has a price" means the same thing here as on the
 * Models screen. Empty means no price in the unit this kind is metered on:
 * a transcription model that publishes only a token rate has none, and shows
 * "No price yet", never `$0.00 / $0.00`.
 *
 * `search` is metered per request whatever its kind's other fields say; a
 * search backend carries `per_search` where the catalogue states one.
 */
export function pricePartsOf(
  kind: KindTab,
  source: RateSource | null,
  selfHosted = false,
): PricePart[] {
  if (!source) return [];
  if (kind === "search") {
    return source.per_search != null ? [{ key: "request", amount: source.per_search }] : [];
  }
  const rates = ratesFor(kind, source, selfHosted);
  if (rates.primary === null) return [];
  const unit = unitOf(kind);
  const parts: PricePart[] = [];
  const cache = () => {
    if (source.cache_read_per_mtok != null)
      parts.push({ key: "cache_read", amount: source.cache_read_per_mtok });
    if (source.cache_write_per_mtok != null)
      parts.push({ key: "cache_write", amount: source.cache_write_per_mtok });
  };
  if (unit === "speech") {
    if (!rates.perCharacter) return [{ key: "in", amount: rates.primary }];
    parts.push({ key: "mchar", amount: rates.primary });
    if (rates.secondary !== null) parts.push({ key: "in", amount: rates.secondary });
    return parts;
  }
  if (unit === "chat" || unit === "mtok" || rates.perToken) {
    parts.push({ key: "in", amount: rates.primary });
    if (rates.secondary !== null) parts.push({ key: "out", amount: rates.secondary });
    // Cached tokens are billed on the token kinds only; an image or an audio
    // minute has no cached slice.
    if (unit === "chat" || unit === "mtok") cache();
    return parts;
  }
  if (unit === "minute") return [{ key: "minute", amount: rates.primary }];
  if (unit === "page") return [{ key: "page", amount: rates.primary }];
  // Image, priced per picture.
  if (source.per_image != null && !isZero(source.per_image)) {
    parts.push({ key: "image", amount: source.per_image });
  }
  for (const [size, amount] of Object.entries(source.per_image_by_size ?? {})) {
    if (!isZero(amount)) parts.push({ key: "image_size", amount, size });
  }
  if (parts.length === 0) parts.push({ key: "image", amount: rates.primary });
  if (source.per_extra_megapixel != null && !isZero(source.per_extra_megapixel)) {
    parts.push({ key: "extra_megapixel", amount: source.per_extra_megapixel });
  }
  return parts;
}

export function hasPrice(row: Pick<CatalogueRow, "kind" | "price" | "selfHosted">): boolean {
  return ratesFor(row.kind, row.price, row.selfHosted).primary !== null;
}

/**
 * One status per row. A model an administrator switched off is Inactive
 * whatever else is true of it; then an off provider, which explains why a
 * live-looking model does not answer; then a missing price. The order is also
 * what the amber count on a tab means: a model is counted only when its price
 * is the one thing between it and Active.
 */
export function statusOf(row: CatalogueRow): ModelStatus {
  if (!row.active) return "inactive";
  if (row.aliasBlocked === "inactive") return "inactive";
  if (!row.providerActive || row.aliasBlocked === "provider_off") return "provider_off";
  if (!hasPrice(row)) return "needs_price";
  return "active";
}

/** A provider's region counts as EU for `eu` and for `eu-…` tags. */
export function isEuRegion(region: string | null | undefined): boolean {
  return region === "eu" || (region?.startsWith("eu-") ?? false);
}

export interface ProviderGroup {
  key: string;
  name: string;
  selfHosted: boolean;
  eu: boolean;
  router: boolean;
  rows: CatalogueRow[];
}

/** Rows grouped by provider, groups and rows in name order. */
export function groupByProvider(
  rows: CatalogueRow[],
  providers: AdminProvider[],
): ProviderGroup[] {
  const meta = new Map(providers.map((provider) => [provider.id, provider]));
  const groups = new Map<string, ProviderGroup>();
  for (const row of rows) {
    let group = groups.get(row.providerKey);
    if (!group) {
      const provider = meta.get(row.providerKey);
      group = {
        key: row.providerKey,
        name: row.providerName,
        selfHosted: false,
        eu: isEuRegion(provider?.catalogue?.region),
        router: provider?.kind === "router" || row.model?.provider_kind === "router",
        rows: [],
      };
      groups.set(row.providerKey, group);
    }
    if (row.selfHosted) group.selfHosted = true;
    group.rows.push(row);
  }
  const ordered = [...groups.values()];
  // The group for aliases whose target is off this page goes last.
  ordered.sort((a, b) =>
    a.key === ALIAS_GROUP_KEY ? 1 : b.key === ALIAS_GROUP_KEY ? -1 : a.name.localeCompare(b.name),
  );
  for (const group of ordered) {
    group.rows.sort((a, b) => a.name.localeCompare(b.name));
  }
  return ordered;
}

/** What the Models screen's filters send to the server (see `useModels`). */
export interface Filters {
  provider: string;
  status: ModelStatus | "";
  localOnly: boolean;
}

export const NO_FILTERS: Filters = { provider: "", status: "", localOnly: false };

export function filtersActive(filters: Filters): boolean {
  return filters.provider !== "" || filters.status !== "" || filters.localOnly;
}
