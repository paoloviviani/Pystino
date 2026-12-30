import { formatMoney } from "@llmp/ui";
import { m } from "../paraglide/messages.js";
import type { PricePart } from "./modelCatalogue";

/**
 * One rate of a price with its unit, as the discovery dialog and the model
 * page's price headline both write it.
 */
export function pricePartLabel(part: PricePart, currency: string, exact: boolean): string {
  // Token rates read with the default milli-unit cap; a rate per minute, page
  // or picture is a fraction of a cent, so it gets four places. A search
  // request costs as little as 0.00075, so it gets five places.
  const digits =
    part.key === "in" || part.key === "out" || part.key.startsWith("cache")
      ? undefined
      : part.key === "request"
        ? 5
        : 4;
  const amount = formatMoney(part.amount, currency, { exact, maxDecimals: digits });
  switch (part.key) {
    case "in":
      return m["admin_models.discover.price.in"]({ amount });
    case "out":
      return m["admin_models.discover.price.out"]({ amount });
    case "cache_read":
      return m["admin_models.discover.price.cache_read"]({ amount });
    case "cache_write":
      return m["admin_models.discover.price.cache_write"]({ amount });
    case "minute":
      return m["admin_models.discover.price.minute"]({ amount });
    case "mchar":
      return m["admin_models.discover.price.mchar"]({ amount });
    case "page":
      return m["admin_models.discover.price.page"]({ amount });
    case "image":
      return m["admin_models.discover.price.image"]({ amount });
    case "image_size":
      return m["admin_models.discover.price.image_size"]({ amount, size: part.size ?? "" });
    case "extra_megapixel":
      return m["admin_models.discover.price.extra_megapixel"]({ amount });
    case "request":
      return m["admin_models.discover.price.request"]({ amount });
  }
}
