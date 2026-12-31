import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Me } from "../lib/types";
import { jsonResponse } from "../test-helpers";
import { Profile } from "./Profile";

const RESEARCH = { id: "g1", name: "research", description: "The research lab" };
const FINANCE = { id: "g2", name: "finance", description: null };

function me(overrides: Partial<Me> = {}): Me {
  return {
    id: "u1",
    email: "alice@example.org",
    display_name: "Alice",
    is_admin: false,
    groups: [RESEARCH, FINANCE],
    default_billing_group: RESEARCH,
    issuer: "local",
    has_password: true,
    capabilities: { code_agents: true, api_keys: true, local_connectors: true, byok: false, console: true },
    api_keys_can_be_shown: false,
    chat_enabled: true,
    chat_url: "",
    bundled_login: null,
    ...overrides,
  };
}

function renderProfile(user: Me = me()) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <Profile me={user} />
    </QueryClientProvider>,
  );
}

const save = () => screen.getByRole("button", { name: "Save" });
const billing = () => screen.getByRole("combobox", { name: "Default billing group" });

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Profile", () => {
  it("says who you are, and marks an administrator", () => {
    renderProfile(me({ is_admin: true }));
    expect(screen.getByRole("heading", { level: 1, name: "User profile" })).toBeInTheDocument();
    expect(screen.getByText("Alice")).toBeInTheDocument();
    expect(screen.getByText("alice@example.org")).toBeInTheDocument();
    expect(screen.getByText("Administrator")).toBeInTheDocument();
    expect(screen.getByText("About this server")).toBeInTheDocument();
  });

  it("has no Administrator badge for other users", () => {
    renderProfile();
    expect(screen.queryByText("Administrator")).not.toBeInTheDocument();
  });

  it("only lists the groups", () => {
    renderProfile();
    const [research, finance] = screen.getAllByRole("listitem");
    expect(within(research!).getByText("The research lab")).toBeInTheDocument();
    expect(finance).toHaveTextContent(/^finance$/);
    expect(within(screen.getByRole("list")).queryByRole("button")).not.toBeInTheDocument();
  });

  it("shows the default billing group in a select of the user's groups", () => {
    renderProfile();
    expect(billing()).toHaveDisplayValue("research");
    expect(within(billing()).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "research",
      "finance",
    ]);
  });

  it("shows the only group as text", () => {
    renderProfile(me({ groups: [RESEARCH] }));
    expect(screen.getByRole("heading", { name: "Default billing group" })).toBeInTheDocument();
    expect(screen.getAllByText("research")).toHaveLength(2);
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });

  it("asks for a choice when there is no default yet", () => {
    renderProfile(me({ groups: [RESEARCH], default_billing_group: null }));
    expect(billing()).toHaveDisplayValue("Choose a group");
    expect(save()).toBeDisabled();
  });

  it("says so in one sentence when the user is in no group", () => {
    renderProfile(me({ groups: [], default_billing_group: null }));
    expect(screen.getByText("You are not in any group.")).toBeInTheDocument();
    expect(screen.queryByRole("list")).not.toBeInTheDocument();
    expect(screen.queryByText("Default billing group")).not.toBeInTheDocument();
  });

  it("saves the chosen group through the self-service endpoint", async () => {
    const fetchMock = vi.fn(async () => jsonResponse(me({ default_billing_group: FINANCE })));
    vi.stubGlobal("fetch", fetchMock);
    renderProfile();

    await userEvent.selectOptions(billing(), "finance");
    await userEvent.click(save());

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const call = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(String(call[0])).toContain("/api/me/default-billing-group");
    expect(call[1].method).toBe("PUT");
    expect(JSON.parse(call[1].body as string)).toEqual({ group_id: "g2" });
  });

  it("shows the server's refusal", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ error: { message: "You are not a member of that group." } }), {
            status: 403,
            headers: { "content-type": "application/json" },
          }),
      ),
    );
    renderProfile();

    await userEvent.selectOptions(billing(), "finance");
    await userEvent.click(save());

    expect(await screen.findByText("You are not a member of that group.")).toBeInTheDocument();
    expect(billing()).toHaveDisplayValue("finance");
    expect(save()).toBeEnabled();
  });

  it("saves nothing until the button is pressed", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    renderProfile();
    expect(save()).toBeDisabled();
    await userEvent.selectOptions(billing(), "finance");
    expect(save()).toBeEnabled();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("changes the password of a bundled login", async () => {
    renderProfile(me({ bundled_login: "alice" }));
    expect(screen.getByRole("heading", { name: "Password" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Change password…" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("Current password");
  });

  it("says where an external password is managed", () => {
    renderProfile(me({ issuer: "https://git.example.org/realm" }));
    expect(
      screen.getByText(
        "Your password is managed by your sign-in provider (git.example.org). Change it there.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Change password…" })).not.toBeInTheDocument();
  });

  it("gives no address for an issuer that has none", () => {
    renderProfile(me({ issuer: "local" }));
    expect(
      screen.getByText("Your password is managed by your sign-in provider. Change it there."),
    ).toBeInTheDocument();
  });
});
