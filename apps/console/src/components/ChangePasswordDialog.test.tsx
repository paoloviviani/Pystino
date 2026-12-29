import { ToastProvider } from "@llmp/ui";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Me } from "../lib/types";
import { Shell } from "./Shell";

function me(overrides: Partial<Me> = {}): Me {
  return {
    id: "u1",
    email: "dave@example.org",
    display_name: "Dave",
    is_admin: false,
    groups: [],
    default_billing_group: null,
    issuer: "https://gw.example.org/authelia",
    has_password: false,
    capabilities: null,
    chat_enabled: true,
    chat_url: "",
    bundled_login: "dave",
    ...overrides,
  };
}

function renderShell(user: Me = me()) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <MemoryRouter>
          <Shell me={user}>
            <p>content</p>
          </Shell>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
  return client;
}

// `fireEvent`, not `userEvent`, for the menu: see Shell.test.tsx.
function openMenu() {
  fireEvent.click(screen.getByRole("button", { name: /Dave/ }));
}

async function openDialog() {
  openMenu();
  fireEvent.click(await screen.findByRole("menuitem", { name: "Change password…" }));
  await screen.findByRole("dialog", { name: "Change password" });
}

const field = (label: string) => screen.getByLabelText(label, { selector: "input" });

async function fill(current: string, next: string, repeat = next) {
  const user = userEvent.setup();
  if (current) await user.type(field("Current password"), current);
  await user.type(field("New password"), next);
  await user.type(field("Repeat new password"), repeat);
  return user;
}

function stubFetch(status: number, body?: unknown) {
  const fetch = vi.fn(async () => new Response(body ? JSON.stringify(body) : null, { status }));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

afterEach(() => vi.unstubAllGlobals());

describe("Change password", () => {
  it("is not offered to a user without a bundled login", async () => {
    renderShell(me({ bundled_login: null }));
    openMenu();
    await screen.findByRole("menuitem", { name: "Sign out" });
    expect(screen.queryByRole("menuitem", { name: "Change password…" })).toBeNull();
  });

  it("sends both passwords, says so and closes, keeping nothing", async () => {
    const fetch = stubFetch(204);
    const client = renderShell();
    await openDialog();
    const user = await fill("old password 123", "new password 456");
    await user.keyboard("{Enter}");

    await screen.findByText("Password changed");
    expect(fetch).toHaveBeenCalledWith(
      "/api/me/password",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({
          current_password: "old password 123",
          new_password: "new password 456",
          sign_out_others: false,
        }),
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Change password" })).toBeNull());
    await waitFor(() => expect(client.getMutationCache().getAll()).toHaveLength(0));
    await openDialog();
    expect(field("Current password")).toHaveValue("");
    expect(field("New password")).toHaveValue("");
  });

  it("names the login for a password manager", async () => {
    renderShell();
    await openDialog();
    const username = document.querySelector('input[autocomplete="username"]');
    expect(username).toHaveValue("dave");
    expect(field("Current password")).toHaveAttribute("autocomplete", "current-password");
    expect(field("New password")).toHaveAttribute("autocomplete", "new-password");
    expect(field("Repeat new password")).toHaveAttribute("autocomplete", "new-password");
  });

  it("says a mismatch and a short password at the field, sending nothing", async () => {
    const fetch = stubFetch(204);
    renderShell();
    await openDialog();
    const user = await fill("old password 123", "short", "shorter");
    await user.keyboard("{Enter}");

    expect(screen.getByText("Use at least 10 characters.")).toBeInTheDocument();
    expect(screen.getByText("The two new passwords differ.")).toBeInTheDocument();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("stays open on a wrong current password and clears only that field", async () => {
    stubFetch(400, {
      error: { message: "The current password is wrong.", code: "wrong_password" },
    });
    renderShell();
    await openDialog();
    const user = await fill("not it", "new password 456");
    await user.click(screen.getByRole("button", { name: "Change password" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("The current password is wrong.");
    expect(field("Current password")).toHaveValue("");
    expect(field("New password")).toHaveValue("new password 456");
  });

  it("keeps every field on another refusal", async () => {
    stubFetch(429, { error: { message: "Too many attempts. Try again later." } });
    renderShell();
    await openDialog();
    const user = await fill("old password 123", "new password 456");
    await user.keyboard("{Enter}");

    expect(await screen.findByRole("alert")).toHaveTextContent("Try again later.");
    expect(field("Current password")).toHaveValue("old password 123");
  });

  it("asks to sign out everywhere else only when ticked", async () => {
    const fetch = stubFetch(204);
    renderShell();
    await openDialog();
    const box = screen.getByRole("checkbox", { name: /Sign out everywhere else/ });
    expect(box).not.toBeChecked();
    expect(
      screen.getByText(
        "Ends your other browser sessions and the chat. Your computers must be paired again.",
      ),
    ).toBeInTheDocument();
    const user = await fill("old password 123", "new password 456");
    await user.click(box);
    await user.keyboard("{Tab}");
    await user.click(screen.getByRole("button", { name: "Change password" }));

    await screen.findByText("Password changed");
    const [, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(init.body as string).sign_out_others).toBe(true);
  });

  it("does not speak of a chat where there is none", async () => {
    renderShell(me({ chat_enabled: false }));
    await openDialog();
    expect(screen.getByText("Ends your other browser sessions.")).toBeInTheDocument();
    expect(screen.queryByText(/chat/)).toBeNull();
  });
});
