import { describe, expect, it } from "vitest";
import { spentAndReserved } from "./quota-reserved";

describe("spentAndReserved", () => {
  it("splits what the counter holds into spent and reserved", () => {
    expect(spentAndReserved("8.556", "6.556")).toMatchObject({
      spent: expect.closeTo(2, 9),
      spentText: "2",
      reserved: 6.556,
      reservedText: "6.556",
    });
  });

  it("treats a missing or null reserved as none, leaving the figure as it came", () => {
    for (const reserved of [undefined, null, "0"]) {
      expect(spentAndReserved("8.556", reserved)).toEqual({
        spent: 8.556,
        spentText: "8.556",
        reserved: 0,
        reservedText: "0",
      });
    }
  });

  it("never reserves more than the counter holds, nor a negative amount", () => {
    expect(spentAndReserved("3", "9").spent).toBe(0);
    expect(spentAndReserved("3", "9").reserved).toBe(3);
    expect(spentAndReserved("3", "-1").reserved).toBe(0);
  });
});
