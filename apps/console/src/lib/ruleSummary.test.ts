import { describe, expect, it } from "vitest";
import { isWideRoute } from "./layout";
import { summariseRule } from "./ruleSummary";
import type { RedactionPolicy } from "./types";

function policy(overrides: Partial<RedactionPolicy> = {}): RedactionPolicy {
  return {
    default_mode: "off",
    engine: null,
    formats: {},
    entities: {},
    custom_entities: [],
    patterns: [],
    keywords: [],
    allow_list: [],
    ...overrides,
  };
}

const entity = (mode: RedactionPolicy["default_mode"]) => ({
  mode,
  threshold: null,
});

describe("summariseRule", () => {
  it("says so when the rule does nothing", () => {
    expect(summariseRule(policy())).toBe(
      "Does nothing yet. Every kind of data is left as written.",
    );
  });

  it("names one or two types and counts more, strongest first", () => {
    expect(
      summariseRule(
        policy({
          entities: {
            PERSON: entity("redact"),
            LOCATION: entity("redact"),
            ORGANIZATION: entity("redact"),
            CREDIT_CARD: entity("block"),
          },
          patterns: [
            { name: "A", regex: "a", mode: "redact" },
            { name: "B", regex: "b", mode: "redact" },
          ],
        }),
      ),
    ).toBe("Blocks payment card number, redacts 3 kinds of data, 2 custom patterns.");
  });

  it("joins two names, and keeps a label nobody here knows as it is", () => {
    expect(
      summariseRule(
        policy({
          entities: { IBAN_CODE: entity("block"), TICKET_ID: entity("block") },
        }),
      ),
    ).toBe("Blocks bank account (IBAN) and TICKET_ID.");
  });

  it("reports a default above Off and the types it is lifted from", () => {
    expect(
      summariseRule(policy({ default_mode: "redact", entities: { URL: entity("off") } })),
    ).toBe("Redacts everything else, leaves web address as written.");
    expect(summariseRule(policy({ default_mode: "block" }))).toBe("Blocks everything it finds.");
  });

  it("does not repeat the default for a row set to Off under an Off default", () => {
    expect(summariseRule(policy({ entities: { URL: entity("off") } }))).toBe(
      "Does nothing yet. Every kind of data is left as written.",
    );
  });

  it("counts the allowlist", () => {
    expect(summariseRule(policy({ default_mode: "redact", allow_list: ["a.org"] }))).toBe(
      "Redacts everything it finds, never hides 1 listed value.",
    );
  });
});

describe("an allowlist the gateway ignores", () => {
  const listed = policy({ default_mode: "redact", allow_list: ["a.org"] });

  it("is not promised in the summary", () => {
    const text = summariseRule(listed, true);
    expect(text).not.toContain("never hides");
    expect(text).toBe(
      "Redacts everything it finds, ignores its never-hide list, because the rule for every request has its own.",
    );
  });

  it("says nothing about it when there is no list", () => {
    expect(summariseRule(policy({ default_mode: "block" }), true)).toBe(
      "Blocks everything it finds.",
    );
  });
});

describe("isWideRoute", () => {
  it("is wide for the list and for one rule's page, new or edit", () => {
    // Every Privacy tab has one width, so the page does not jump between them.
    expect(isWideRoute("/admin/privacy")).toBe(false);
    expect(isWideRoute("/admin/privacy/policies")).toBe(false);
    // A model's page keeps its list's width, on your own providers too.
    expect(isWideRoute("/me/models/3f2c")).toBe(true);
    // Usage and summary pages match the listing pages' width.
    expect(isWideRoute("/reports")).toBe(true);
    expect(isWideRoute("/admin/reports")).toBe(true);
    expect(isWideRoute("/")).toBe(true);
    expect(isWideRoute("/keys")).toBe(true);
    expect(isWideRoute("/profile")).toBe(false);
    expect(isWideRoute("/admin/settings")).toBe(false);
    expect(isWideRoute("/admin/privacy/policies/new")).toBe(true);
    expect(isWideRoute("/admin/privacy/policies/3f2c/")).toBe(true);
  });

  it("is not wide for a form elsewhere", () => {
    expect(isWideRoute("/admin/settings")).toBe(false);
    expect(isWideRoute("/admin/privacy/policies/a/b")).toBe(false);
  });
});
