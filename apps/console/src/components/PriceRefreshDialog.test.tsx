import { describe, expect, it } from "vitest";
import { rates } from "./PriceRefreshDialog";

const value = (overrides: Partial<NonNullable<Parameters<typeof rates>[0]>>) => ({
  input_per_mtok: "0.000000000000",
  output_per_mtok: "0.000000000000",
  cache_read_per_mtok: null,
  cache_write_per_mtok: null,
  per_image: null,
  per_page: null,
  per_minute: null,
  per_mchar: null,
  per_extra_megapixel: null,
  currency: "EUR",
  ...overrides,
});

describe("a price in the refresh preview", () => {
  it("reads a self-hosted chat row by its token rates, not by a unit stored as zero", () => {
    expect(
      rates(
        value({
          input_per_mtok: "1",
          output_per_mtok: "2",
          per_page: "0.000000000000",
          per_minute: "0E-12",
          per_image: "0",
        }),
      ),
    ).toBe("€1.00 / €2.00");
  });

  it("names the unit that is charged", () => {
    expect(rates(value({ per_page: "0", per_minute: "0.006" }))).toBe("€0.006 / min");
    expect(rates(value({ per_image: "0.04" }))).toBe("€0.04 / image");
  });

  it("falls back to the token rates when nothing is charged", () => {
    expect(rates(value({ per_page: "0" }))).toBe("€0.00 / €0.00");
  });
});
