import { Checkbox, Disclosure, FieldGroup, Radio, Textarea } from "@llmp/ui";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

// Here and not in packages/ui, whose tests run without a DOM: its component
// behaviour is covered where the components are used.
afterEach(cleanup);

describe("Checkbox and Radio", () => {
  it("names the box by its label and describes it by its hint", () => {
    render(<Checkbox label="Public" hint="Every user can use it." />);
    const box = screen.getByRole("checkbox", { name: "Public" });
    expect(box).toHaveAccessibleDescription("Every user can use it.");
  });

  it("keeps an explicit aria-label over the visible words", () => {
    render(<Checkbox aria-label="Research: API keys" label="API keys" hint="Keys." />);
    expect(screen.getByRole("checkbox", { name: "Research: API keys" })).toBeInTheDocument();
  });

  it("toggles from a click on its words, and not when disabled", async () => {
    const user = userEvent.setup();
    const change = vi.fn();
    const off = vi.fn();
    render(
      <>
        <Checkbox boxed label="Tools" onChange={change} />
        <Checkbox label="Images" disabled onChange={off} />
      </>,
    );
    await user.click(screen.getByText("Tools"));
    await user.click(screen.getByText("Images"));
    expect(change).toHaveBeenCalledTimes(1);
    expect(off).not.toHaveBeenCalled();
  });

  it("is a radio", () => {
    render(<Radio label="Existing group" name="target" />);
    expect(screen.getByRole("radio", { name: "Existing group" })).toBeInTheDocument();
  });
});

describe("FieldGroup", () => {
  it("is a group named by its legend and described by its hint", () => {
    render(
      <FieldGroup label="Groups" hint="Pick any.">
        <Checkbox label="Research" />
      </FieldGroup>,
    );
    const group = screen.getByRole("group", { name: "Groups" });
    expect(group).toHaveAccessibleDescription("Pick any.");
  });
});

describe("Textarea", () => {
  it("is labelled, and shows its hint until there is an error", () => {
    const { rerender } = render(<Textarea label="Sample" hint="Any text." />);
    const field = screen.getByRole("textbox", { name: "Sample" });
    expect(field).toHaveAccessibleDescription("Any text.");
    rerender(<Textarea label="Sample" hint="Any text." error="Too long." />);
    expect(field).toHaveAccessibleDescription("Too long.");
    expect(field).toHaveAttribute("aria-invalid", "true");
  });
});

describe("Disclosure", () => {
  const details = () => screen.getByText("More").closest("details")!;

  it("opens and closes from its summary, and says so", async () => {
    const user = userEvent.setup();
    const toggled = vi.fn();
    render(
      <Disclosure summary="More" onToggle={toggled}>
        body
      </Disclosure>,
    );
    expect(details().open).toBe(false);
    await user.click(screen.getByText("More"));
    expect(details().open).toBe(true);
    await vi.waitFor(() => expect(toggled).toHaveBeenLastCalledWith(true));
  });

  it("stays open while locked", async () => {
    const user = userEvent.setup();
    render(
      <Disclosure summary="More" open locked>
        body
      </Disclosure>,
    );
    await user.click(screen.getByText("More"));
    expect(details().open).toBe(true);
  });
});
