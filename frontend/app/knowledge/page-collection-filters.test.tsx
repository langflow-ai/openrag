/**
 * Regression (MF-63): two collection filters, each holding different files
 * that were ingested into it through the API. Selecting one in the Knowledge
 * page must scope the table to that collection, the same way `filter_id` does
 * on /v1/search. Before the fix the page sent only the four dimensions it
 * knew, all "*", so either filter returned every file.
 *
 * The handlers stand in for the server: they scope by the `filter_id` the page
 * sends, which is the contract the backend tests cover against the real
 * filter resolution.
 */

import { act, fireEvent } from "@testing-library/react";
import { HttpResponse, http } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useKnowledgeFilter } from "@/contexts/knowledge-filter-context";
import { authPresets } from "@/test-utils/fixtures/auth";
import { renderWithProviders, screen, waitFor } from "@/test-utils/render";
import { setMockLocation } from "@/test-utils/router";
import ProtectedSearchPage from "./page";

function collectionFilter(id: string) {
  return {
    id,
    name: id,
    description: "",
    owner: "u",
    created_at: "",
    updated_at: "",
    query_data: JSON.stringify({
      query: "",
      filters: {
        data_sources: ["*"],
        document_types: ["*"],
        owners: ["*"],
        connector_types: ["*"],
        labels: [`collection:${id}`],
      },
      limit: 10,
      scoreThreshold: 0,
      color: "zinc",
      icon: "filter",
    }),
  };
}

const LEGAL = collectionFilter("legal");
const MARKETING = collectionFilter("marketing");

const MEMBERS: Record<string, string[]> = {
  legal: ["nda.pdf"],
  marketing: ["launch-plan.pdf"],
};
const EVERY_FILE = [...MEMBERS.legal, ...MEMBERS.marketing];

interface ScopedRequest {
  endpoint: "search" | "files";
  filterId: string | null;
}

let requests: ScopedRequest[] = [];
const last = () => requests[requests.length - 1];

function chunkFor(filename: string) {
  return {
    filename,
    mimetype: "application/pdf",
    page: 1,
    text: `${filename} body`,
    score: 1,
    owner: "u",
    connector_type: "local",
  };
}

function Controls() {
  const { setSelectedFilter } = useKnowledgeFilter();
  return (
    <>
      <button type="button" onClick={() => setSelectedFilter(LEGAL)}>
        select-legal
      </button>
      <button type="button" onClick={() => setSelectedFilter(MARKETING)}>
        select-marketing
      </button>
    </>
  );
}

async function click(el: HTMLElement) {
  await act(async () => {
    fireEvent.click(el);
  });
}

async function renderPage() {
  setMockLocation({ pathname: "/knowledge" });
  renderWithProviders(
    <>
      <Controls />
      <ProtectedSearchPage />
    </>,
    {
      providers: "all",
      auth: authPresets.admin,
      handlers: [
        http.post("/api/search", async ({ request }) => {
          const body = (await request.json()) as { filter_id?: string };
          const filterId = body.filter_id ?? null;
          requests.push({ endpoint: "search", filterId });
          const files = filterId ? (MEMBERS[filterId] ?? []) : EVERY_FILE;
          return HttpResponse.json({
            results: files.map(chunkFor),
            warnings: [],
          });
        }),
        http.get("/api/files", ({ request }) => {
          const filterId = new URL(request.url).searchParams.get("filter_id");
          requests.push({ endpoint: "files", filterId });
          const files = filterId ? (MEMBERS[filterId] ?? []) : EVERY_FILE;
          return HttpResponse.json({
            files: files.map((filename) => ({
              filename,
              mimetype: "application/pdf",
              chunk_count: 1,
            })),
            total: files.length,
            is_approximate: false,
            page: 1,
            page_size: 25,
            after_key: null,
          });
        }),
        http.get("/api/upload_options", () => HttpResponse.json({})),
        http.get("/api/connectors", () =>
          HttpResponse.json({ connectors: [] }),
        ),
        http.get("/api/connectors/:name/defaults", () => HttpResponse.json({})),
      ],
    },
  );
  await waitFor(() => expect(requests.length).toBeGreaterThan(0));
}

vi.setConfig({ testTimeout: 20_000 });

describe("Knowledge page with two collection filters", () => {
  beforeEach(() => {
    requests = [];
  });

  it("scopes the table to the selected collection only", async () => {
    await renderPage();

    await click(screen.getByRole("button", { name: "select-legal" }));
    await waitFor(() => expect(last().filterId).toBe("legal"));
    expect(await screen.findByText("nda.pdf")).toBeInTheDocument();
    expect(screen.queryByText("launch-plan.pdf")).not.toBeInTheDocument();

    await click(screen.getByRole("button", { name: "select-marketing" }));
    await waitFor(() => expect(last().filterId).toBe("marketing"));
    expect(await screen.findByText("launch-plan.pdf")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByText("nda.pdf")).not.toBeInTheDocument(),
    );
  });

  it("never asks for the other collection while one is selected", async () => {
    await renderPage();
    await click(screen.getByRole("button", { name: "select-legal" }));
    await waitFor(() => expect(last().filterId).toBe("legal"));
    const since = requests.length;
    await screen.findByText("nda.pdf");

    const after = requests.slice(since - 1);
    expect(after.every((r) => r.filterId === "legal")).toBe(true);
  });
});
