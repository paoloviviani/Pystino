/**
 * What a quota bar shows when some of the counter is held for running requests.
 *
 * The API's `current_value` is what the counter holds (spent plus reserved) and
 * `reserved` is the part of it that requests still running have reserved and not
 * yet spent. The bar draws the spent part solid and the reserved part hatched,
 * so the two are subtracted here, once, for every screen that draws a quota.
 *
 * `reserved` is absent or null when it cannot be told (an older gateway, or a
 * counter the ledger could not be compared with): then nothing is hatched and
 * the whole figure is drawn as spent, exactly as before.
 *
 * Floats are fine here: these numbers only size a bar and fill a caption that
 * rounds to cents; the exact strings stay in the API.
 */
export interface SpentAndReserved {
  /** Spent, as a number for the bar. */
  spent: number;
  /** Spent, as a decimal string for a money caption. */
  spentText: string;
  /** Reserved, as a number for the bar (0 when none or unknown). */
  reserved: number;
  /** Reserved, as a decimal string for a money caption. */
  reservedText: string;
}

export function spentAndReserved(
  currentValue: string,
  reserved: string | null | undefined,
): SpentAndReserved {
  const total = Number(currentValue);
  const held = reserved == null ? 0 : Math.min(Math.max(Number(reserved), 0), total);
  const spent = total - held;
  return {
    spent,
    spentText: held === 0 ? currentValue : trim(spent),
    reserved: held,
    reservedText: held === 0 ? "0" : (reserved as string),
  };
}

function trim(value: number): string {
  // Nano-currency resolution is the counter's; anything finer is float noise.
  return value.toFixed(9).replace(/\.?0+$/, "") || "0";
}
