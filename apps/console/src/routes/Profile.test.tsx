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

const chooseButtons = () => screen.queryAllByRole("button", { name: /^Bill by default/ });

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

  it("lists the groups, marks the billed one and offers the others", () => {
    renderProfile();
    const [research, finance] = screen.getAllByRole("listitem");
    expect(within(research!).getByText("The research lab")).toBeInTheDocument();
    expect(within(research!).getByText("Billed by default")).toBeInTheDocument();
    expect(within(research!).queryByRole("button")).not.toBeInTheDocument();
    expect(within(finance!).queryByText("Billed by default")).not.toBeInTheDocument();
    expect(within(finance!).getByRole("button", { name: "Bill by default: finance" })).toBeInTheDocument();
  });

  it("offers nothing when the only group is already the default", () => {
    renderProfile(me({ groups: [RESEARCH] }));
    expect(chooseButtons()).toHaveLength(0);
  });

  it("offers the only group when there is no default yet", () => {
    renderProfile(me({ groups: [RESEARCH], default_billing_group: null }));
    expect(chooseButtons()).toHaveLength(1);
  });

  it("says so in one sentence when the user is in no group", () => {
    renderProfile(me({ groups: [], default_billing_group: null }));
    expect(screen.getByText("You are not in any group.")).toBeInTheDocument();
    expect(screen.queryByRole("list")).not.toBeInTheDocument();
  });

  it("saves the chosen group through the self-service endpoint", async () => {
    const fetchMock = vi.fn(async () => jsonResponse(me({ default_billing_group: FINANCE })));
    vi.stubGlobal("fetch", fetchMock);
    renderProfile();

    await userEvent.click(screen.getByRole("button", { name: "Bill by default: finance" }));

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

    await userEvent.click(screen.getByRole("button", { name: "Bill by default: finance" }));

    expect(await screen.findByText("You are not a member of that group.")).toBeInTheDocument();
  });

  it("offers a password change only for a bundled login", async () => {
    const first = renderProfile();
    expect(screen.queryByRole("button", { name: "Change password…" })).not.toBeInTheDocument();
    first.unmount();

    renderProfile(me({ bundled_login: "alice" }));
    await userEvent.click(screen.getByRole("button", { name: "Change password…" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("Current password");
  });
});
