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
import type { ReactNode } from "react";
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

const SMALL_MEMBERS: Record<string, string[]> = {
  legal: ["nda.pdf"],
  marketing: ["launch-plan.pdf"],
};
let MEMBERS = SMALL_MEMBERS;
const everyFile = () => Object.values(MEMBERS).flat();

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

async function renderPage(extra?: ReactNode) {
  setMockLocation({ pathname: "/knowledge" });
  renderWithProviders(
    <>
      <Controls />
      {extra}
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
          const files = filterId ? (MEMBERS[filterId] ?? []) : everyFile();
          return HttpResponse.json({
            results: files.map(chunkFor),
            warnings: [],
          });
        }),
        http.get("/api/files", ({ request }) => {
          const filterId = new URL(request.url).searchParams.get("filter_id");
          requests.push({ endpoint: "files", filterId });
          const files = filterId ? (MEMBERS[filterId] ?? []) : everyFile();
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
    MEMBERS = SMALL_MEMBERS;
  });

  it("scopes the table to the selected collection only", async () => {
    await renderPage();

    await click(screen.getByRole("button", { name: "select-legal" }));
    await waitFor(() => expect(last().filterId).toBe("legal"));
    expect(await screen.findByText("nda.pdf")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByText("launch-plan.pdf")).not.toBeInTheDocument(),
    );

    await click(screen.getByRole("button", { name: "select-marketing" }));
    await waitFor(() => expect(last().filterId).toBe("marketing"));
    expect(await screen.findByText("launch-plan.pdf")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByText("nda.pdf")).not.toBeInTheDocument(),
    );
  });

  it("lists a collection through the paginated file list, not chunk search", async () => {
    await renderPage();
    await click(screen.getByRole("button", { name: "select-legal" }));
    await waitFor(() => expect(last().filterId).toBe("legal"));
    await screen.findByText("nda.pdf");

    const scoped = requests.filter((r) => r.filterId === "legal");
    expect(scoped.length).toBeGreaterThan(0);
    expect(scoped.every((r) => r.endpoint === "files")).toBe(true);
  });

  it("keeps an ordinary saved filter on search, which maps child pages to their website", async () => {
    let selectOrdinary: () => void = () => {};
    function OrdinaryControl() {
      const { setSelectedFilter } = useKnowledgeFilter();
      selectOrdinary = () =>
        setSelectedFilter({
          ...LEGAL,
          id: "docs-pages",
          query_data: JSON.stringify({
            query: "",
            filters: {
              data_sources: ["guide-page"],
              document_types: ["*"],
              owners: ["*"],
              connector_types: ["*"],
            },
          }),
        });
      return null;
    }
    await renderPage(<OrdinaryControl />);
    await act(async () => selectOrdinary());

    await waitFor(() => expect(last().filterId).toBe("docs-pages"));
    expect(last().endpoint).toBe("search");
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

  it("goes back to page 1 when switching between collections", async () => {
    // Two pages each. Both filters have the same all-wildcard conditions, so
    // only the filter id tells them apart.
    const thirty = (prefix: string) =>
      Array.from({ length: 30 }, (_, i) => `${prefix}-${i}.pdf`);
    MEMBERS = { legal: thirty("legal"), marketing: thirty("marketing") };
    await renderPage();

    await click(screen.getByRole("button", { name: "select-legal" }));
    await screen.findByText(/Page 1 of 2/);
    await click(screen.getByRole("button", { name: "Next page" }));
    await screen.findByText(/Page 2 of 2/);

    await click(screen.getByRole("button", { name: "select-marketing" }));
    await waitFor(() => expect(last().filterId).toBe("marketing"));
    expect(await screen.findByText(/Page 1 of 2/)).toBeInTheDocument();
  });
});
