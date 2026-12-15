/**
 * ChunksPage — tests for highlight wiring through the real component.
 *
 * Per AGENTS.md: mock the network, not the module. We drive
 * useFileScopedChunksQuery through MSW handlers so the URL params, request
 * payload, React Query wiring, and rendered output all stay under test.
 *
 * Geometry-dependent behaviour belongs in Playwright; jsdom has no layout engine.
 */

import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import type { ChunkResult } from "@/app/api/queries/useGetSearchQuery";
import { authPresets } from "@/test-utils/fixtures/auth";
import { server } from "@/test-utils/msw/server";
import { renderWithProviders, waitFor } from "@/test-utils/render";
import { mockRouter, setMockLocation } from "@/test-utils/router";
import ProtectedChunksPage from "./page";

function chunk(overrides: Partial<ChunkResult> = {}): ChunkResult {
  return {
    filename: "test.pdf",
    mimetype: "application/pdf",
    page: 1,
    text: "The quick brown fox",
    score: 1,
    chunk_id: "c1",
    ...overrides,
  };
}

/** Install a /api/search handler and record every request body. */
function serveSearch(chunks: ChunkResult[]) {
  const calls: { query: string }[] = [];
  server.use(
    http.post("/api/search", async ({ request }) => {
      const body = (await request.json()) as { query: string };
      calls.push({ query: body.query });
      return HttpResponse.json({ results: chunks, warnings: [] });
    }),
  );
  return calls;
}

describe("ChunksPage — highlight wiring", () => {
  it("fires only the wildcard request when no ?q= param is present", async () => {
    setMockLocation({
      pathname: "/knowledge/chunks",
      searchParams: { filename: "test.pdf" },
    });
    const calls = serveSearch([chunk()]);

    renderWithProviders(<ProtectedChunksPage />, {
      providers: ["auth", "knowledgeFilter"],
      auth: authPresets.admin,
    });

    await waitFor(() => expect(calls.length).toBeGreaterThanOrEqual(1));
    expect(calls.every((call) => call.query === "*")).toBe(true);
  });

  it("fires a second request with the search query when ?q= is present", async () => {
    setMockLocation({
      pathname: "/knowledge/chunks",
      searchParams: { filename: "test.pdf", q: "brown fox" },
    });
    const calls = serveSearch([
      chunk({ highlights: ["quick <mark>brown fox</mark>"] }),
    ]);

    renderWithProviders(<ProtectedChunksPage />, {
      providers: ["auth", "knowledgeFilter"],
      auth: authPresets.admin,
    });

    await waitFor(() => expect(calls.length).toBeGreaterThanOrEqual(2));
    expect(calls.some((call) => call.query === "*")).toBe(true);
    expect(calls.some((call) => call.query === "brown fox")).toBe(true);
  });

  it("fires both wildcard and search requests when only some chunks match the search query", async () => {
    setMockLocation({
      pathname: "/knowledge/chunks",
      searchParams: { filename: "test.pdf", q: "fox" },
    });

    const queriesSeen: string[] = [];
    server.use(
      http.post("/api/search", async ({ request }) => {
        const body = (await request.json()) as { query: string };
        queriesSeen.push(body.query);
        if (body.query === "*") {
          return HttpResponse.json({
            results: [
              chunk({ chunk_id: "c1", text: "The quick brown fox" }),
              chunk({ chunk_id: "c2", text: "Unrelated content here" }),
            ],
            warnings: [],
          });
        }
        return HttpResponse.json({
          results: [
            chunk({
              chunk_id: "c1",
              text: "The quick brown fox",
              highlights: ["quick <mark>fox</mark>"],
            }),
          ],
          warnings: [],
        });
      }),
    );

    renderWithProviders(<ProtectedChunksPage />, {
      providers: ["auth", "knowledgeFilter"],
      auth: authPresets.admin,
    });

    await waitFor(() => expect(queriesSeen.length).toBeGreaterThanOrEqual(2));
    expect(queriesSeen).toContain("*");
    expect(queriesSeen).toContain("fox");
  });

  it("renders highlighted mark elements for matching chunks", async () => {
    setMockLocation({
      pathname: "/knowledge/chunks",
      searchParams: { filename: "test.pdf", q: "fox" },
    });

    server.use(
      http.post("/api/search", async ({ request }) => {
        const body = (await request.json()) as { query: string };
        if (body.query === "*") {
          return HttpResponse.json({
            results: [chunk({ chunk_id: "c1", text: "The quick brown fox" })],
            warnings: [],
          });
        }
        return HttpResponse.json({
          results: [
            chunk({
              chunk_id: "c1",
              text: "The quick brown fox",
              highlights: ["The quick brown <mark>fox</mark>"],
            }),
          ],
          warnings: [],
        });
      }),
    );

    const { container } = renderWithProviders(<ProtectedChunksPage />, {
      providers: ["auth", "knowledgeFilter"],
      auth: authPresets.admin,
    });

    await waitFor(() =>
      expect(container.querySelector("mark")).toBeInTheDocument(),
    );
    expect(container.querySelector("mark")?.textContent).toBe("fox");
  });
});

/**
 * A minimal /api/search response carrying per-chunk access-control fields.
 * The query aggregates these onto the File object, making them visible in the
 * detail panel when chunkCount > 0.
 */
function searchHandler(
  chunkOverrides: Partial<ChunkResult>,
  sharePointGroupMemberDetailsEnabled?: boolean,
) {
  const baseChunk: ChunkResult = {
    filename: "access-test.pdf",
    mimetype: "application/pdf",
    page: 1,
    text: "Sample content",
    score: 1,
    chunk_id: "c1",
  };
  return http.post("/api/search", () =>
    HttpResponse.json({
      results: [{ ...baseChunk, ...chunkOverrides }],
      warnings: [],
      sharepoint_group_member_details_enabled:
        sharePointGroupMemberDetailsEnabled,
    }),
  );
}

function serveFile(chunkOverrides: Partial<ChunkResult>) {
  server.use(searchHandler(chunkOverrides));
}

describe("ChunksPage — access-control sections", () => {
  it("renders every allowed_users entry (line 224)", async () => {
    setMockLocation({
      pathname: "/knowledge/chunks",
      searchParams: { filename: "access-test.pdf" },
    });
    serveFile({
      allowed_users: ["alice@example.com", "bob@example.com"],
      filename: "access-test.pdf",
    });

    renderWithProviders(<ProtectedChunksPage />, {
      providers: ["tooltip", "auth", "knowledgeFilter"],
      auth: authPresets.admin,
    });

    await screen.findByText("alice@example.com", {}, { timeout: 5000 });
    expect(screen.getByText("bob@example.com")).toBeTruthy();
    expect(screen.getByText("Allowed users")).toBeTruthy();
  });

  it("renders every allowed_groups entry (line 256)", async () => {
    setMockLocation({
      pathname: "/knowledge/chunks",
      searchParams: { filename: "access-test.pdf" },
    });
    serveFile({
      allowed_groups: ["admins", "editors"],
      filename: "access-test.pdf",
    });

    renderWithProviders(<ProtectedChunksPage />, {
      providers: ["tooltip", "auth", "knowledgeFilter"],
      auth: authPresets.admin,
    });

    await screen.findByText("admins", {}, { timeout: 5000 });
    expect(screen.getByText("editors")).toBeTruthy();
    expect(screen.getByText("Allowed groups")).toBeTruthy();
  });

  it("shows principal and group display names instead of canonical ids", async () => {
    setMockLocation({
      pathname: "/knowledge/chunks",
      searchParams: { filename: "access-test.pdf" },
    });
    serveFile({
      filename: "access-test.pdf",
      allowed_users: ["i:0#.w|corp\\alice"],
      allowed_groups: ["g:spserver:farm:members"],
      allowed_principals: ["u:spserver:farm:alice", "g:spserver:farm:members"],
      allowed_principal_labels: [
        {
          principal: "u:spserver:farm:alice",
          kind: "user",
          display_name: "Alice",
          external_id: "i:0#.w|corp\\alice",
        },
        {
          principal: "g:spserver:farm:members",
          kind: "group",
          display_name: "Alpha Members",
          external_id: "7",
        },
      ],
    });

    renderWithProviders(<ProtectedChunksPage />, {
      providers: ["tooltip", "auth", "knowledgeFilter"],
      auth: authPresets.admin,
    });

    await screen.findByText("Allowed principals", {}, { timeout: 5000 });
    // Allowed users and Allowed principals both resolve to the label's name.
    expect(screen.getAllByText("Alice")).toHaveLength(2);
    expect(screen.getByText("Alpha Members")).toBeTruthy();
    expect(screen.queryByText("i:0#.w|corp\\alice")).toBeNull();
    expect(screen.queryByText("g:spserver:farm:members")).toBeNull();
    expect(screen.queryByText("u:spserver:farm:alice")).toBeNull();
  });

  const members = "g:sp:farm:members";
  const finance = "g:sp:farm:finance";
  const engineering = "g:sp:farm:engineering";
  // Alice: direct and via Members; Bob: via Members only; Carol: a label with
  // no direct/via (written before grants were recorded); finance: an AD group
  // with no listed members; engineering: a group with no label at all.
  const serveGroupedFile = ({
    enabled,
    memberLabelsRecorded = true,
    connectorType = "sharepoint_onprem",
  }: {
    enabled?: boolean;
    memberLabelsRecorded?: boolean;
    connectorType?: string;
  } = {}) => {
    setMockLocation({
      pathname: "/knowledge/chunks",
      searchParams: { filename: "access-test.pdf" },
    });
    const file: Partial<ChunkResult> = {
      filename: "access-test.pdf",
      connector_type: connectorType,
      allowed_users: [
        "alice@corp.example",
        "bob@corp.example",
        "carol@corp.example",
      ],
      allowed_groups: [members, finance, engineering],
      allowed_principals: [
        "u:sp:farm:alice",
        "u:sp:farm:bob",
        "u:sp:farm:carol",
        members,
        finance,
        engineering,
      ],
      allowed_principal_labels: [
        {
          principal: members,
          kind: "group",
          display_name: "Alpha Members",
          external_id: "7",
          direct: true,
        },
        {
          principal: finance,
          kind: "group",
          display_name: "CORP\\finance",
          direct: true,
        },
        {
          principal: "u:sp:farm:alice",
          kind: "user",
          display_name: "Alice",
          email: "alice@corp.example",
          direct: true,
          via: memberLabelsRecorded ? [members] : undefined,
        },
        ...(memberLabelsRecorded
          ? [
              {
                principal: "u:sp:farm:bob",
                kind: "user",
                display_name: "Bob",
                email: "bob@corp.example",
                direct: false,
                via: [members],
              },
            ]
          : []),
        {
          principal: "u:sp:farm:carol",
          kind: "user",
          display_name: "Carol",
          email: "carol@corp.example",
        },
      ],
    };
    renderWithProviders(<ProtectedChunksPage />, {
      providers: ["tooltip", "auth", "knowledgeFilter"],
      auth: authPresets.admin,
      handlers: [searchHandler(file, enabled)],
    });
  };

  it.each([
    undefined,
    false,
  ])("shows only direct grants with member details = %s", async (enabled) => {
    serveGroupedFile({ enabled });

    await screen.findByText("Direct access", {}, { timeout: 5000 });
    expect(screen.getByText("Alice")).toBeTruthy();
    expect(screen.getByText("Alpha Members")).toBeTruthy();
    expect(screen.getByText("CORP\\finance")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Alpha Members/ })).toBeNull();
    expect(screen.queryByText(/bob|carol/i)).toBeNull();
    expect(screen.queryByText(engineering)).toBeNull();
    expect(screen.queryByText("no members listed")).toBeNull();
  });

  it("shows only group names for a file indexed before grants were recorded", async () => {
    setMockLocation({
      pathname: "/knowledge/chunks",
      searchParams: { filename: "access-test.pdf" },
    });
    // No label has direct/via: Alice may be a direct grant or a member.
    renderWithProviders(<ProtectedChunksPage />, {
      providers: ["tooltip", "auth", "knowledgeFilter"],
      auth: authPresets.admin,
      handlers: [
        searchHandler({
          filename: "access-test.pdf",
          connector_type: "sharepoint_onprem",
          allowed_users: ["alice@corp.example", "bob@corp.example"],
          allowed_groups: [members, finance],
          allowed_principals: [
            "u:sp:farm:alice",
            "u:sp:farm:bob",
            members,
            finance,
          ],
          allowed_principal_labels: [
            {
              principal: members,
              kind: "group",
              display_name: "Alpha Members",
              external_id: "7",
            },
            {
              principal: "u:sp:farm:alice",
              kind: "user",
              display_name: "Alice",
              email: "alice@corp.example",
            },
            {
              principal: "u:sp:farm:bob",
              kind: "user",
              display_name: "Bob",
              email: "bob@corp.example",
            },
          ],
        }),
      ],
    });

    await screen.findByText("Groups", {}, { timeout: 5000 });
    expect(screen.getByText("Alpha Members")).toBeTruthy();
    // An unlabelled group falls back to its canonical id.
    expect(screen.getByText(finance)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Alpha Members/ })).toBeNull();
    expect(screen.queryByText(/alice|bob/i)).toBeNull();
    expect(screen.queryByText("Allowed users")).toBeNull();
  });

  it("does not show unlabelled members as direct after opting in before re-sync", async () => {
    serveGroupedFile({ enabled: true, memberLabelsRecorded: false });

    await screen.findByText("Direct access", {}, { timeout: 5000 });
    expect(screen.getByText("Alice")).toBeTruthy();
    expect(screen.getByText("Alpha Members")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Alpha Members/ })).toBeNull();
    expect(screen.queryByText(/bob/i)).toBeNull();
    // An unlabelled group may only have been reached through another group.
    expect(screen.queryByText(engineering)).toBeNull();
  });

  it("lists unlabelled grants as direct access for other connectors", async () => {
    serveGroupedFile({
      enabled: false,
      memberLabelsRecorded: false,
      connectorType: "google_drive",
    });

    await screen.findByText("Direct access", {}, { timeout: 5000 });
    // The SharePoint flag does not apply: the grouped view is used.
    expect(screen.getByText("Alice")).toBeTruthy();
    expect(screen.getByText("Carol")).toBeTruthy();
    // Values no label explains are still access: shown as they are.
    expect(screen.getByText("bob@corp.example")).toBeTruthy();
    expect(screen.getByText("u:sp:farm:bob")).toBeTruthy();
    // So is a group without a label: listed by its canonical id.
    expect(screen.getByText(engineering)).toBeTruthy();
    expect(screen.getByText("Alpha Members")).toBeTruthy();
    expect(screen.getByText("CORP\\finance")).toBeTruthy();
    expect(screen.getAllByText("no members listed")).toHaveLength(3);
  });

  it("groups members under the group that granted them when labels say how", async () => {
    serveGroupedFile({ enabled: true });

    await screen.findByText("Direct access", {}, { timeout: 5000 });
    expect(screen.queryByText("Allowed principals")).toBeNull();
    // Alice is granted directly; Bob appears once the group is expanded.
    expect(screen.getByText("Alice")).toBeTruthy();
    expect(screen.queryByText("Bob")).toBeNull();
    // A label without direct/via is still access, so Carol stays listed.
    expect(screen.getByText("Carol")).toBeTruthy();
    expect(screen.getByText("no members listed")).toBeTruthy();

    await userEvent.click(
      screen.getByRole("button", { name: /Alpha Members/ }),
    );
    expect(await screen.findByText("Bob")).toBeTruthy();
    expect(
      screen.getByRole("img", { name: "Also has direct access" }),
    ).toBeTruthy();
    expect(screen.queryByText("also direct")).toBeNull();
  });

  it("expands a group and explains a memberless group from the keyboard", async () => {
    const user = userEvent.setup();
    serveGroupedFile({ enabled: true });

    const button = await screen.findByRole(
      "button",
      { name: /Alpha Members/ },
      { timeout: 5000 },
    );
    // The disclosure button is the only focus target in its row.
    expect(button.querySelector("[tabindex]")).toBeNull();
    for (let i = 0; i < 50 && document.activeElement !== button; i++) {
      await user.tab();
    }
    expect(document.activeElement).toBe(button);
    expect((await screen.findByRole("tooltip")).textContent).toBe(
      `7 · ${members}`,
    );
    await user.keyboard("{Enter}");
    expect(await screen.findByText("Bob")).toBeTruthy();
    // The arrow rotates on aria-expanded: the tooltip overwrites data-state.
    expect(button.getAttribute("aria-expanded")).toBe("true");

    const badge = screen.getByText("no members listed");
    for (let i = 0; i < 50 && document.activeElement !== badge; i++) {
      await user.tab();
    }
    expect(document.activeElement).toBe(badge);
    expect((await screen.findByRole("tooltip")).textContent).toMatch(
      /may be empty/,
    );
  });

  it("opens an entry's identifier tooltip from the keyboard", async () => {
    const user = userEvent.setup();
    setMockLocation({
      pathname: "/knowledge/chunks",
      searchParams: { filename: "access-test.pdf" },
    });
    serveFile({
      filename: "access-test.pdf",
      allowed_groups: ["g:spserver:farm:members"],
      allowed_principals: ["g:spserver:farm:members"],
      allowed_principal_labels: [
        {
          principal: "g:spserver:farm:members",
          kind: "group",
          display_name: "Alpha Members",
          external_id: "7",
        },
      ],
    });

    renderWithProviders(<ProtectedChunksPage />, {
      providers: ["tooltip", "auth", "knowledgeFilter"],
      auth: authPresets.admin,
    });

    const name = await screen.findByText(
      "Alpha Members",
      {},
      { timeout: 5000 },
    );
    for (let i = 0; i < 50 && document.activeElement !== name; i++) {
      await user.tab();
    }
    expect(document.activeElement).toBe(name);
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip.textContent).toBe("7 · g:spserver:farm:members");
  });
});
