import { describe, expect, it } from "vitest";
import { buttonClasses } from "./Button";
import { controlClass } from "./controls";

/*
 * Two colour utilities on one element are settled by their order in the stylesheet, not in the
 * class list, so a state's colour has to replace the default one rather than be added to it.
 */
const has = (classes: string, name: string) => classes.split(" ").includes(name);

describe("a state's colour replaces the default", () => {
  it("gives a quiet button in the danger tone only the danger ink", () => {
    for (const variant of ["secondary", "ghost"] as const) {
      const classes = buttonClasses(variant, "md", "danger");
      expect(has(classes, "text-danger")).toBe(true);
      expect(has(classes, "text-ink")).toBe(false);
      expect(has(classes, "text-ink-muted")).toBe(false);
      expect(has(classes, "hover:text-ink")).toBe(false);
    }
    expect(buttonClasses("danger", "md", "danger")).toBe(buttonClasses("danger", "md"));
  });

  it("gives an invalid field only the danger border", () => {
    const invalid = controlClass(undefined, true);
    expect(has(invalid, "border-danger")).toBe(true);
    expect(has(invalid, "border-line")).toBe(false);
    expect(has(invalid, "hover:border-line-strong")).toBe(false);
    expect(has(controlClass(), "border-line")).toBe(true);
  });
});
