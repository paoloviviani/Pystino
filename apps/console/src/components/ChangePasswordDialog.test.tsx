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
    expect(field("Current password")).toHaveFocus();
    // Cleared by the dialog, not left empty by the reader: no second complaint.
    expect(screen.queryByText("Enter your current password.")).toBeNull();
  });

  it("says that the current password is missing, at the field, and goes there", async () => {
    const fetch = stubFetch(204);
    renderShell();
    await openDialog();
    const user = await fill("", "new password 456");
    await user.click(screen.getByRole("button", { name: "Change password" }));

    expect(screen.getByText("Enter your current password.")).toBeInTheDocument();
    expect(field("Current password")).toHaveAttribute("aria-invalid", "true");
    expect(field("Current password")).toHaveFocus();
    expect(fetch).not.toHaveBeenCalled();
  });

  it.each([
    ["short", "shorter", "New password"],
    ["new password 456", "another one 789", "Repeat new password"],
  ])("goes to the first field it refuses (%s, %s)", async (next, repeat, label) => {
    stubFetch(204);
    renderShell();
    await openDialog();
    const user = await fill("old password 123", next, repeat);
    await user.click(screen.getByRole("button", { name: "Change password" }));

    expect(field(label)).toHaveFocus();
  });

  it("does not call a change failed when only the sign-outs did", async () => {
    stubFetch(503, {
      error: {
        message: "Your password was changed, but your other sessions could not be ended.",
        code: "sessions_not_ended",
      },
    });
    renderShell();
    await openDialog();
    const user = await fill("old password 123", "new password 456");
    await user.keyboard("{Enter}");

    const notice = await screen.findByRole("alert");
    expect(notice).toHaveTextContent("your other sessions could not be ended.");
    expect(notice).not.toHaveTextContent("Could not change the password");
    for (const label of ["Current password", "New password", "Repeat new password"]) {
      expect(field(label)).toHaveValue("");
    }
    expect(screen.queryByText("Enter your current password.")).toBeNull();
  });

  const UNCONFIRMED =
    "The answer did not arrive. Your password may have changed: try signing in with the new one before trying again.";

  it.each([
    [
      "a network failure",
      async () => {
        throw new TypeError("Failed to fetch");
      },
    ],
    ["a proxy's error page", async () => new Response("<html>bad gateway</html>", { status: 502 })],
  ])("does not know what happened after %s", async (_, answer) => {
    vi.stubGlobal("fetch", vi.fn(answer));
    renderShell();
    await openDialog();
    const user = await fill("old password 123", "new password 456");
    await user.keyboard("{Enter}");

    const notice = await screen.findByRole("alert");
    expect(notice).toHaveTextContent(UNCONFIRMED);
    expect(notice).not.toHaveTextContent("Could not change the password");
  });

  it("shows the gateway's own words for a 503 it did send", async () => {
    stubFetch(503, {
      error: { message: "The password could not be changed right now.", code: "service_unavailable" },
    });
    renderShell();
    await openDialog();
    const user = await fill("old password 123", "new password 456");
    await user.keyboard("{Enter}");

    const notice = await screen.findByRole("alert");
    expect(notice).toHaveTextContent("The password could not be changed right now.");
    expect(notice).toHaveTextContent("Could not change the password");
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
        "Ends your other browser sessions and the chat. Your computers must be paired again. API keys keep working.",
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
    expect(
      screen.getByText("Ends your other browser sessions. API keys keep working."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/chat/)).toBeNull();
  });
});
