import { act, fireEvent } from "@testing-library/react";
import { HttpResponse, http } from "msw";
import { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useAuth } from "@/contexts/auth-context";
import { useKnowledgeFilter } from "@/contexts/knowledge-filter-context";
import { toLocalDayStartISOString } from "@/lib/time-utils";
import { authPresets, withAuth } from "@/test-utils/fixtures/auth";
import { server } from "@/test-utils/msw/server";
import { renderWithProviders, screen, waitFor } from "@/test-utils/render";
import { KnowledgeDateRangeFilter } from "./knowledge-date-range-filter";
import { KnowledgeFilterPanel } from "./knowledge-filter-panel";

vi.mock("@/lib/analytics", () => ({ trackButton: vi.fn() }));

// The real brand provider reads localStorage; the picker only needs this flag.
vi.mock("@/contexts/brand-context", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/contexts/brand-context")>()),
  useIsCloudBrand: () => false,
}));

const AFTER = "2026-10-07T07:00:00.000Z";
const BEFORE = "2026-10-11T06:59:59.999999Z";
const CONTEXT = {
  from: "2026-10-07",
  to: "2026-10-10",
  timezone: "America/Los_Angeles",
};

const auth = withAuth(authPresets.admin, {
  me: { run_mode: "oss" },
  usersMe: { permissions: ["kf:create", "kf:edit:own"] },
});

type OneSided = { created_after?: string; created_before?: string };

function saved(withDates: boolean, oneSided?: OneSided) {
  return {
    id: "f1",
    name: "PDFs",
    description: "",
    owner: "user-1",
    created_at: "",
    updated_at: "",
    query_data: JSON.stringify({
      query: "",
      filters: {
        data_sources: ["*"],
        document_types: ["application/pdf"],
        owners: ["*"],
        connector_types: ["*"],
        ...(oneSided
          ? oneSided
          : withDates && { created_after: AFTER, created_before: BEFORE }),
      },
      ...((withDates || oneSided) && {
        date_range_context: oneSided ? { timezone: CONTEXT.timezone } : CONTEXT,
      }),
      limit: 10,
      scoreThreshold: 0,
      color: "zinc",
      icon: "filter",
    }),
  };
}

function Harness({
  withDates,
  create = false,
  oneSided,
}: {
  withDates: boolean;
  create?: boolean;
  oneSided?: OneSided;
}) {
  const { setSelectedFilter, dateRange, setDateRange, startCreateMode } =
    useKnowledgeFilter();
  // biome-ignore lint/correctness/useExhaustiveDependencies: select once on mount
  useEffect(() => {
    if (!create) setSelectedFilter(saved(withDates, oneSided));
  }, []);
  return (
    <>
      <button type="button" onClick={startCreateMode}>
        start-create
      </button>
      <button
        type="button"
        onClick={() => setDateRange({ from: new Date(2026, 8, 1) })}
      >
        toolbar-range
      </button>
      <output data-testid="toolbar">{dateRange ? "set" : "none"}</output>
      <KnowledgeFilterPanel />
    </>
  );
}

let putBody: { queryData?: string } | undefined;
let postBody: { name?: string; queryData?: string } | undefined;
// A getter keeps TypeScript from narrowing the callback-assigned variable to never.
const createdBody = () => postBody;

async function renderPanel(withDates: boolean, oneSided?: OneSided) {
  putBody = undefined;
  server.use(
    http.post("/api/search", () => HttpResponse.json({ aggregations: {} })),
    http.put("/api/knowledge-filter/f1", async ({ request }) => {
      putBody = (await request.json()) as { queryData?: string };
      return HttpResponse.json({
        success: true,
        filter: saved(withDates, oneSided),
      });
    }),
  );
  renderWithProviders(<Harness withDates={withDates} oneSided={oneSided} />, {
    providers: ["auth", "knowledgeFilter"],
    auth,
  });
  await screen.findByText("Date ingested");
}

const savedQueryData = () => JSON.parse(putBody?.queryData ?? "{}");

async function click(el: HTMLElement) {
  await act(async () => {
    fireEvent.click(el);
  });
}

async function save() {
  await click(await screen.findByRole("button", { name: /update filter/i }));
  await waitFor(() => expect(putBody).toBeDefined());
  return savedQueryData();
}

describe("KnowledgeFilterPanel date ingested", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 9, 23, 12));
  });
  afterEach(() => vi.useRealTimers());

  it("saves an unchanged dated filter with its exact bounds and context", async () => {
    await renderPanel(true);
    const data = await save();
    expect(data.filters.created_after).toBe(AFTER);
    expect(data.filters.created_before).toBe(BEFORE);
    expect(data.filters.document_types).toEqual(["application/pdf"]);
    expect(data.date_range_context).toEqual(CONTEXT);
    expect(data.filters.date_range_context).toBeUndefined();
  });

  it("saves a filter without dates unrestricted", async () => {
    await renderPanel(false);
    const data = await save();
    expect(data.filters).not.toHaveProperty("created_after");
    expect(data.filters).not.toHaveProperty("created_before");
    expect(data).not.toHaveProperty("date_range_context");
  });

  it("clears a saved range by choosing All dates", async () => {
    await renderPanel(true);
    await click(screen.getByRole("button", { name: /–/ }));
    await click(await screen.findByRole("button", { name: "All dates" }));
    await click(screen.getByRole("button", { name: "Apply" }));
    const data = await save();
    expect(data.filters).not.toHaveProperty("created_after");
    expect(data.filters).not.toHaveProperty("created_before");
    expect(data).not.toHaveProperty("date_range_context");
  });

  it("does not save a temporary toolbar range", async () => {
    await renderPanel(false);
    await click(screen.getByRole("button", { name: "toolbar-range" }));
    expect(screen.getByTestId("toolbar")).toHaveTextContent("set");
    const data = await save();
    expect(data.filters).not.toHaveProperty("created_after");
    expect(data).not.toHaveProperty("date_range_context");
  });

  it("creates a filter with the range picked in the toolbar", async () => {
    postBody = undefined;
    server.use(
      http.post("/api/search", () => HttpResponse.json({ aggregations: {} })),
      http.post("/api/knowledge-filter", async ({ request }) => {
        postBody = (await request.json()) as typeof postBody;
        return HttpResponse.json({ success: true, filter: saved(false) });
      }),
    );
    renderWithProviders(<Harness withDates={false} create />, {
      providers: ["auth", "knowledgeFilter"],
      auth,
    });
    await click(screen.getByRole("button", { name: "toolbar-range" }));
    expect(screen.getByTestId("toolbar")).toHaveTextContent("set");

    await click(screen.getByRole("button", { name: "start-create" }));
    await screen.findByText("Date ingested");
    expect(screen.getByRole("button", { name: /^from/i })).toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText(/name/i), {
      target: { value: "New filter" },
    });
    await click(screen.getByRole("button", { name: /create filter/i }));
    await waitFor(() => expect(createdBody()).toBeDefined());

    const data = JSON.parse(createdBody()?.queryData ?? "{}");
    expect(data.filters.created_after).toBe(
      toLocalDayStartISOString(new Date(2026, 8, 1)),
    );
    expect(data.filters).not.toHaveProperty("created_before");
    expect(data.date_range_context).toMatchObject({ from: "2026-09-01" });
  });

  it.each([
    ["created_after", { created_after: "2026-10-07T07:00:00.000Z" }],
    ["created_before", { created_before: "2026-10-11T06:59:59.999999Z" }],
  ])("keeps a %s-only range when the field is applied without edits", async (key, oneSided) => {
    await renderPanel(true, oneSided);
    await click(screen.getByRole("button", { name: /^(From|Until) / }));
    await click(await screen.findByRole("button", { name: "Apply" }));

    const data = await save();
    expect(data.filters[key]).toBe(Object.values(oneSided)[0]);
    const other = key === "created_after" ? "created_before" : "created_after";
    expect(data.filters).not.toHaveProperty(other);
  });

  it("offers All dates, 30/60/90 days and a custom range", async () => {
    await renderPanel(false);
    await click(
      screen.getByRole("button", { name: /filter by date ingested/i }),
    );
    for (const name of [
      "All dates",
      "Last 30 days",
      "Last 60 days",
      "Last 90 days",
      "Custom date range",
    ]) {
      expect(screen.getByRole("button", { name })).toBeInTheDocument();
    }
    expect(screen.getByRole("button", { name: "All dates" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("saves a Last 30 days selection as full local-day bounds", async () => {
    await renderPanel(false);
    await click(
      screen.getByRole("button", { name: /filter by date ingested/i }),
    );
    await click(screen.getByRole("button", { name: "Last 30 days" }));
    await click(screen.getByRole("button", { name: "Apply" }));

    const data = await save();
    // today is faked as 2026-10-23, so 30 days is Sep 24 - Oct 23 inclusive.
    expect(new Date(data.filters.created_after).getTime()).toBe(
      new Date(2026, 8, 24).getTime(),
    );
    expect(new Date(data.filters.created_before).getTime()).toBeGreaterThan(
      new Date(2026, 9, 23, 23, 59).getTime(),
    );
    expect(data.date_range_context.from).toBe("2026-09-24");
    expect(data.date_range_context.to).toBe("2026-10-23");
  });

  it("discards the draft on Cancel", async () => {
    await renderPanel(false);
    await click(
      screen.getByRole("button", { name: /filter by date ingested/i }),
    );
    await click(screen.getByRole("button", { name: "Last 90 days" }));
    await click(screen.getByRole("button", { name: "Cancel" }));

    const data = await save();
    expect(data.filters).not.toHaveProperty("created_after");
  });

  it("sets From and To through the date fields", async () => {
    await renderPanel(false);
    await click(
      screen.getByRole("button", { name: /filter by date ingested/i }),
    );
    await click(screen.getByRole("button", { name: "Custom date range" }));
    expect(screen.getByRole("button", { name: "From date" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    // Choosing Custom must not invent a range: both fields start empty.
    expect(screen.getAllByText("Select date")).toHaveLength(2);
    expect(screen.getByRole("button", { name: "All dates" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    const dayButton = (n: number) =>
      screen
        .getAllByRole("gridcell")
        .find(
          (c) =>
            c.tagName === "BUTTON" &&
            !c.className.includes("day-outside") &&
            c.textContent === String(n),
        ) as HTMLElement;
    await click(dayButton(7));
    await click(screen.getByRole("button", { name: "To date" }));
    // The To calendar opens on its own value's month (October).
    await click(dayButton(10));
    await click(screen.getByRole("button", { name: "Apply" }));

    const data = await save();
    // The From calendar opens on the current month (October).
    expect(data.date_range_context.from).toBe("2026-10-07");
    // A To before the draft's start would invert the range; the field keeps it
    // disabled, so the To pick above is the first selectable day on or after From.
    expect(data.date_range_context.to).toBe("2026-10-10");
  });
});

/** Surfaces the resolved run mode so tests can wait for auth to settle. */
function RunModeProbe() {
  const { runMode } = useAuth();
  return <output aria-label="Run mode">{runMode ?? "pending"}</output>;
}

describe("KnowledgeFilterPanel date ingested in SaaS", () => {
  const saasAuth = (v2: boolean) =>
    withAuth(authPresets.admin, {
      me: { run_mode: "saas", date_range_v2: v2 },
      usersMe: { permissions: ["kf:create", "kf:edit:own"] },
    });

  async function renderSaasPanel(v2: boolean) {
    putBody = undefined;
    server.use(
      http.post("/api/search", () => HttpResponse.json({ aggregations: {} })),
      http.put("/api/knowledge-filter/f1", async ({ request }) => {
        putBody = (await request.json()) as { queryData?: string };
        return HttpResponse.json({ success: true, filter: saved(true) });
      }),
    );
    renderWithProviders(
      <>
        <RunModeProbe />
        <Harness withDates />
      </>,
      {
        providers: ["auth", "knowledgeFilter"],
        auth: saasAuth(v2),
      },
    );
    // Wait for auth to report SaaS and for the panel to render, so a missing
    // "Date ingested" below is a real absence, not the loading state.
    await waitFor(() =>
      expect(screen.getByLabelText("Run mode")).toHaveTextContent("saas"),
    );
    await screen.findByRole("button", { name: /update filter/i });
  }

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 9, 23, 12));
  });
  afterEach(() => vi.useRealTimers());

  it("shows the field when the v2 flag is on", async () => {
    await renderSaasPanel(true);
    expect(await screen.findByText("Date ingested")).toBeInTheDocument();
  });

  it("hides the field when the v2 flag is off", async () => {
    await renderSaasPanel(false);
    expect(screen.queryByText("Date ingested")).not.toBeInTheDocument();
  });

  it("keeps the exact saved bounds and context when saving with the field hidden", async () => {
    await renderSaasPanel(false);
    expect(screen.queryByText("Date ingested")).not.toBeInTheDocument();
    const data = await save();
    expect(data.filters.created_after).toBe(AFTER);
    expect(data.filters.created_before).toBe(BEFORE);
    expect(data.date_range_context).toEqual(CONTEXT);
  });
});

describe("KnowledgeFilterPanel keeps unsaved editor dates", () => {
  let v2 = false;

  function Scenario() {
    const { setSelectedFilter, setDateRange } = useKnowledgeFilter();
    const { refreshFeatureFlags } = useAuth();
    // biome-ignore lint/correctness/useExhaustiveDependencies: select once on mount
    useEffect(() => {
      setSelectedFilter(saved(false));
    }, []);
    const picked = { from: new Date(2026, 8, 1), to: new Date(2026, 8, 3) };
    return (
      <>
        <button type="button" onClick={() => setDateRange(picked)}>
          toolbar-both
        </button>
        <button type="button" onClick={() => void refreshFeatureFlags()}>
          refresh-flags
        </button>
        <KnowledgeDateRangeFilter />
        <KnowledgeFilterPanel />
      </>
    );
  }

  async function renderScenario(initialV2: boolean) {
    v2 = initialV2;
    putBody = undefined;
    renderWithProviders(<Scenario />, {
      providers: ["auth", "knowledgeFilter"],
      auth,
      handlers: [
        http.get("/api/auth/me", () =>
          HttpResponse.json({
            ...auth.me,
            run_mode: "oss",
            date_range_v2: v2,
          }),
        ),
        http.post("/api/search", () => HttpResponse.json({ aggregations: {} })),
        http.get("/api/files/upload-histogram", () =>
          HttpResponse.json({ total: 0, days: {} }),
        ),
        http.put("/api/knowledge-filter/f1", async ({ request }) => {
          putBody = (await request.json()) as { queryData?: string };
          return HttpResponse.json({ success: true, filter: saved(false) });
        }),
      ],
    });
    await screen.findByText("Date ingested");
    // The editor draft: Last 90 days, applied but not saved.
    await click(
      screen.getByRole("button", { name: /filter by date ingested/i }),
    );
    await click(screen.getByRole("button", { name: "Last 90 days" }));
    await click(screen.getByRole("button", { name: "Apply" }));
  }

  const draftSurvives = async () => {
    const data = await save();
    // today is faked as 2026-10-23: 90 days back is 2026-07-26.
    expect(data.date_range_context.from).toBe("2026-07-26");
    expect(data.date_range_context.to).toBe("2026-10-23");
  };

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 9, 23, 12));
  });
  afterEach(() => vi.useRealTimers());

  it("survives a classic toolbar range change", async () => {
    await renderScenario(false);
    await click(screen.getByRole("button", { name: "toolbar-both" }));
    await draftSurvives();
  });

  it("survives a V2 toolbar range change", async () => {
    await renderScenario(true);
    await click(screen.getByRole("button", { name: "toolbar-both" }));
    await draftSurvives();
  });

  it("survives V2 being enabled at runtime", async () => {
    await renderScenario(false);
    v2 = true;
    await click(screen.getByRole("button", { name: "refresh-flags" }));
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: /filter by date range/i }),
      ).toBeInTheDocument(),
    );
    await draftSurvives();
  });
});

describe("KnowledgeFilterPanel chat scope", () => {
  const ALL = {
    data_sources: ["*"],
    document_types: ["*"],
    owners: ["*"],
    connector_types: ["*"],
  };

  function unscoped(query: string) {
    return {
      ...saved(false),
      name: "Labs",
      query_data: JSON.stringify({
        query,
        filters: ALL,
        limit: 10,
        scoreThreshold: 0,
        color: "zinc",
        icon: "filter",
      }),
    };
  }

  function ScopeHarness({ query }: { query: string }) {
    const { setSelectedFilter } = useKnowledgeFilter();
    // biome-ignore lint/correctness/useExhaustiveDependencies: select once on mount
    useEffect(() => {
      setSelectedFilter(unscoped(query));
    }, []);
    return <KnowledgeFilterPanel />;
  }

  let searchBodies: Array<Record<string, unknown>>;

  async function renderScope(
    query: string,
    matches: string[] = [],
    typeBuckets: Array<{ key: string; label?: string }> = [],
  ) {
    putBody = undefined;
    searchBodies = [];
    renderWithProviders(<ScopeHarness query={query} />, {
      providers: ["auth", "knowledgeFilter"],
      auth,
      handlers: [
        http.post("/api/search", async ({ request }) => {
          const body = (await request.json()) as Record<string, unknown>;
          searchBodies.push(body);
          return HttpResponse.json({
            aggregations: {
              data_sources: {
                buckets: matches.map((filename) => ({
                  key: filename,
                  doc_count: 1,
                })),
              },
              document_types: {
                buckets: typeBuckets.map((b) => ({ ...b, doc_count: 1 })),
              },
            },
          });
        }),
        http.put("/api/knowledge-filter/f1", async ({ request }) => {
          putBody = (await request.json()) as { queryData?: string };
          return HttpResponse.json({ success: true, filter: unscoped(query) });
        }),
      ],
    });
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /update filter/i }),
      ).toBeEnabled(),
    );
  }

  const clickUpdate = async () =>
    click(screen.getByRole("button", { name: /update filter/i }));

  it("says the filter is not applied in chat while nothing is selected", async () => {
    await renderScope("labs");
    expect(screen.getByText(/not applied in chat/i)).toBeInTheDocument();
  });

  it("offers filenames from the sources list and saves the ticked ones", async () => {
    await renderScope("labs", ["labs.pdf", "labs-notes.txt", "other.md"]);
    await clickUpdate();

    expect(
      await screen.findByRole("heading", {
        name: /this filter won't apply in chat/i,
      }),
    ).toBeInTheDocument();
    expect(
      await screen.findByText(/2 files match "labs"/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("checkbox", { name: "other.md" }),
    ).not.toBeInTheDocument();
    expect(putBody).toBeUndefined();
    expect(searchBodies.some((b) => b.resultMode === "knowledge_sources")).toBe(
      false,
    );

    await click(screen.getByRole("checkbox", { name: "labs-notes.txt" }));
    await click(screen.getByRole("button", { name: /apply and save/i }));

    await waitFor(() => expect(putBody).toBeDefined());
    const data = savedQueryData();
    expect(data.query).toBe("labs");
    expect(data.filters.data_sources).toEqual(["labs.pdf"]);
    expect(data.filters.document_types).toEqual(["*"]);
  });

  it("does not treat a facet count as part of the filename", async () => {
    await renderScope("1", ["labs.pdf"]);
    await clickUpdate();

    expect(await screen.findByText(/no files match "1"/i)).toBeInTheDocument();
    expect(
      screen.queryByRole("checkbox", { name: "labs.pdf" }),
    ).not.toBeInTheDocument();
  });

  it("suggests the document type when the query is a file extension", async () => {
    await renderScope(".txt", [], [{ key: "text/plain", label: "Text" }]);
    await waitFor(() =>
      expect(searchBodies.some((b) => b.query === "*")).toBe(true),
    );
    await clickUpdate();

    expect(await screen.findByRole("checkbox", { name: "Text" })).toBeChecked();
    expect(searchBodies.some((b) => b.resultMode === "knowledge_sources")).toBe(
      false,
    );

    await click(screen.getByRole("button", { name: /apply and save/i }));
    await waitFor(() => expect(putBody).toBeDefined());
    const data = savedQueryData();
    expect(data.filters.document_types).toEqual(["text/plain"]);
    expect(data.filters.data_sources).toEqual(["*"]);
  });

  it("saves unchanged for the Knowledge table only", async () => {
    await renderScope("labs", ["labs.pdf"]);
    await clickUpdate();
    await screen.findByText(/1 file matches "labs"/i);

    await click(
      screen.getByRole("button", { name: /save for knowledge table only/i }),
    );
    await waitFor(() => expect(putBody).toBeDefined());
    const data = savedQueryData();
    expect(data.query).toBe("labs");
    expect(data.filters).toMatchObject(ALL);
  });

  it("saves nothing on Cancel", async () => {
    await renderScope("labs", ["labs.pdf"]);
    await clickUpdate();
    await screen.findByText(/1 file matches "labs"/i);

    await click(screen.getByRole("button", { name: /^cancel$/i }));
    await waitFor(() =>
      expect(
        screen.queryByRole("heading", { name: /won't apply in chat/i }),
      ).not.toBeInTheDocument(),
    );
    expect(putBody).toBeUndefined();
  });

  it("only offers a table-only save when nothing matches", async () => {
    await renderScope("nothing-here", []);
    await clickUpdate();

    expect(
      await screen.findByText(/no files match "nothing-here"/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /apply and save/i }),
    ).not.toBeInTheDocument();
  });
});

describe("KnowledgeFilterPanel collection filter", () => {
  function collection() {
    return {
      id: "f1",
      name: "Legal",
      description: "",
      owner: "user-1",
      created_at: "",
      updated_at: "",
      query_data: JSON.stringify({
        query: "",
        filters: {
          data_sources: ["*"],
          document_types: ["*"],
          owners: ["*"],
          connector_types: ["*"],
          labels: ["collection:f1"],
        },
        limit: 10,
        scoreThreshold: 0,
        color: "zinc",
        icon: "filter",
      }),
    };
  }

  function CollectionHarness() {
    const { setSelectedFilter } = useKnowledgeFilter();
    // biome-ignore lint/correctness/useExhaustiveDependencies: select once on mount
    useEffect(() => {
      setSelectedFilter(collection());
    }, []);
    return <KnowledgeFilterPanel />;
  }

  async function renderCollection() {
    putBody = undefined;
    renderWithProviders(<CollectionHarness />, {
      providers: ["auth", "knowledgeFilter"],
      auth,
      handlers: [
        http.post("/api/search", () => HttpResponse.json({ aggregations: {} })),
        http.put("/api/knowledge-filter/f1", async ({ request }) => {
          putBody = (await request.json()) as { queryData?: string };
          return HttpResponse.json({ success: true, filter: collection() });
        }),
      ],
    });
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /update filter/i }),
      ).toBeEnabled(),
    );
  }

  it("says the filter only covers documents added to it", async () => {
    await renderCollection();
    expect(
      screen.getByText(/only documents added to this filter/i),
    ).toBeInTheDocument();
    // Membership restricts chat, so the "not applied in chat" hint is wrong here.
    expect(screen.queryByText(/not applied in chat/i)).not.toBeInTheDocument();
  });

  it("saves without asking how to scope chat", async () => {
    await renderCollection();
    await click(screen.getByRole("button", { name: /update filter/i }));

    await waitFor(() => expect(putBody).toBeDefined());
    expect(
      screen.queryByRole("heading", { name: /won't apply in chat/i }),
    ).not.toBeInTheDocument();
  });
});
