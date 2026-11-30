import { act, fireEvent } from "@testing-library/react";
import { HttpResponse, http } from "msw";
import { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useKnowledgeFilter } from "@/contexts/knowledge-filter-context";
import {
  countWithinCoverage,
  MAX_HISTOGRAM_DAYS,
} from "@/lib/knowledge-date-range";
import { authPresets, withAuth } from "@/test-utils/fixtures/auth";
import {
  renderWithProviders,
  screen,
  waitFor,
  within,
} from "@/test-utils/render";
import { KnowledgeDateRangeFilter } from "./knowledge-date-range-filter";

let histogramRequests: URL[] = [];

const histogramHandler = http.get(
  "/api/files/upload-histogram",
  ({ request }) => {
    histogramRequests.push(new URL(request.url));
    return HttpResponse.json({
      total: 10,
      days: { "2024-06-20": 1, "2024-06-19": 3, "2024-06-10": 6 },
    });
  },
);

async function click(el: HTMLElement) {
  await act(async () => {
    fireEvent.click(el);
  });
}

/** Surfaces the effective range bounds retrieval would use. */
function Probe() {
  const { effectiveDateRange } = useKnowledgeFilter();
  return (
    <output aria-label="Effective range start">
      {effectiveDateRange.createdAfter ?? "none"}
    </output>
  );
}

function renderV2(v2 = true) {
  renderWithProviders(
    <>
      <KnowledgeDateRangeFilter />
      <Probe />
    </>,
    {
      providers: ["auth", "knowledgeFilter"],
      auth: withAuth(authPresets.admin, {
        me: { run_mode: "oss", date_range_v2: v2 },
      }),
      handlers: [histogramHandler],
    },
  );
}

describe("KnowledgeDateRangeV2 in SaaS", () => {
  beforeEach(() => {
    histogramRequests = [];
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2024, 5, 20, 12));
  });
  afterEach(() => vi.useRealTimers());

  let authMeResponses = 0;

  function renderSaas(v2: boolean) {
    authMeResponses = 0;
    const auth = withAuth(authPresets.admin, {
      me: { run_mode: "saas", date_range_v2: v2 },
    });
    renderWithProviders(<KnowledgeDateRangeFilter />, {
      providers: ["auth", "knowledgeFilter"],
      auth,
      handlers: [
        http.get("/api/auth/me", () => {
          authMeResponses += 1;
          return HttpResponse.json({
            ...auth.me,
            run_mode: "saas",
            date_range_v2: v2,
          });
        }),
        histogramHandler,
      ],
    });
  }

  it("shows the V2 picker when the flag is on", async () => {
    renderSaas(true);
    await click(
      await screen.findByRole("button", { name: /filter by date range/i }),
    );
    expect(await screen.findByText("Quick ranges")).toBeInTheDocument();
    expect(screen.getByText("Custom range")).toBeInTheDocument();
  });

  it("hides the picker and requests no histogram when the flag is off", async () => {
    renderSaas(false);
    // Wait for /auth/me to answer and the provider to apply it before asserting
    // absence, otherwise the loading state would pass vacuously.
    await waitFor(() => expect(authMeResponses).toBeGreaterThan(0));
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });
    expect(
      screen.queryByRole("button", { name: /filter by date range/i }),
    ).not.toBeInTheDocument();
    expect(histogramRequests).toHaveLength(0);
  });
});

describe("KnowledgeDateRangeV2", () => {
  beforeEach(() => {
    histogramRequests = [];
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2024, 5, 20, 12));
  });
  afterEach(() => vi.useRealTimers());

  it("keeps the classic picker when the flag is off", async () => {
    renderV2(false);
    const trigger = await screen.findByRole("button", {
      name: /filter by date range/i,
    });
    await click(trigger);
    expect(await screen.findByText("Apply filter")).toBeInTheDocument();
    // Classic keeps the two-pane layout: no quarters and no Custom range link.
    expect(screen.queryByText("Custom range")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /^This quarter/ }),
    ).not.toBeInTheDocument();
  });

  it("shows the compact picker with counts when the flag is on", async () => {
    renderV2();
    await click(
      await screen.findByRole("button", { name: /filter by date range/i }),
    );
    expect(screen.getByText("Quick ranges")).toBeInTheDocument();
    expect((await screen.findAllByText("10")).length).toBeGreaterThan(0);
    expect(screen.getByText("Custom range")).toBeInTheDocument();
  });

  it("applies a preset as the toolbar range", async () => {
    renderV2();
    await click(
      await screen.findByRole("button", { name: /filter by date range/i }),
    );
    await click(await screen.findByRole("button", { name: /^Today/ }));
    await waitFor(() => {
      expect(
        screen.getByLabelText("Effective range start"),
      ).not.toHaveTextContent("none");
    });
  });

  it("opens the custom range view and goes back", async () => {
    renderV2();
    await click(
      await screen.findByRole("button", { name: /filter by date range/i }),
    );
    await click(await screen.findByText("Custom range"));
    expect(
      await screen.findByRole("button", { name: "Apply filter" }),
    ).toBeDisabled();
    await click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("Quick ranges")).toBeInTheDocument();
  });

  it("offers quarter presets", async () => {
    renderV2();
    await click(
      await screen.findByRole("button", { name: /filter by date range/i }),
    );
    expect(
      await screen.findByRole("button", { name: /^This quarter/ }),
    ).toBeInTheDocument();
    await click(screen.getByRole("button", { name: /^Last quarter/ }));
    // 2024-06-20 is in Q2, so last quarter starts on 2024-01-01.
    await waitFor(() =>
      expect(screen.getByLabelText("Effective range start")).toHaveTextContent(
        new Date(2024, 0, 1).toISOString().slice(0, 10),
      ),
    );
  });

  it("lets the calendar go back past the histogram cap", async () => {
    renderV2();
    await click(
      await screen.findByRole("button", { name: /filter by date range/i }),
    );
    await click(await screen.findByText("Custom range"));
    const prev = await screen.findByRole("button", { name: /previous month/i });
    for (let i = 0; i < 30; i++) await click(prev);
    expect(prev).toBeEnabled();
  });

  it("never requests a histogram window older than the cap", async () => {
    renderV2();
    await click(
      await screen.findByRole("button", { name: /filter by date range/i }),
    );
    await waitFor(() => expect(histogramRequests.length).toBeGreaterThan(0));
    const start = new Date(
      histogramRequests[0].searchParams.get("start") ?? "",
    );
    const ageDays = (Date.now() - start.getTime()) / 86_400_000;
    expect(ageDays).toBeLessThanOrEqual(MAX_HISTOGRAM_DAYS + 1);
  });
});

const AFTER = "2026-10-07T07:00:00.000Z";
const BEFORE = "2026-10-11T06:59:59.999999Z";
const savedFilter = {
  id: "f1",
  name: "Saved",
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
      created_after: AFTER,
      created_before: BEFORE,
    },
    date_range_context: {
      from: "2026-10-07",
      to: "2026-10-10",
      timezone: "America/Los_Angeles",
    },
    limit: 10,
    scoreThreshold: 0,
    color: "zinc",
    icon: "filter",
  }),
};

function Controls() {
  const { setSelectedFilter, setDateRange } = useKnowledgeFilter();
  return (
    <>
      <button type="button" onClick={() => setSelectedFilter(savedFilter)}>
        select-saved
      </button>
      <button
        type="button"
        onClick={() =>
          setDateRange({ from: new Date(2024, 5, 1), to: new Date(2024, 5, 3) })
        }
      >
        toolbar-range
      </button>
    </>
  );
}

function renderControlled() {
  renderWithProviders(
    <>
      <KnowledgeDateRangeFilter />
      <Controls />
      <Probe />
    </>,
    {
      providers: ["auth", "knowledgeFilter"],
      auth: withAuth(authPresets.admin, {
        me: { run_mode: "oss", date_range_v2: true },
      }),
      handlers: [histogramHandler],
    },
  );
}

describe("KnowledgeDateRangeV2 clearing", () => {
  beforeEach(() => {
    histogramRequests = [];
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2024, 5, 20, 12));
  });
  afterEach(() => vi.useRealTimers());

  it("clears a toolbar range", async () => {
    renderControlled();
    await click(await screen.findByRole("button", { name: "toolbar-range" }));
    expect(
      screen.getByLabelText("Effective range start"),
    ).not.toHaveTextContent("none");
    await click(
      await screen.findByRole("button", { name: "Clear date range" }),
    );
    expect(screen.getByLabelText("Effective range start")).toHaveTextContent(
      "none",
    );
  });

  it("clears to an explicit 'Any time', not back to the saved bounds", async () => {
    renderControlled();
    await click(await screen.findByRole("button", { name: "select-saved" }));
    expect(screen.getByLabelText("Effective range start")).toHaveTextContent(
      AFTER,
    );
    await click(
      await screen.findByRole("button", { name: "Clear date range" }),
    );
    expect(screen.getByLabelText("Effective range start")).toHaveTextContent(
      "none",
    );
    expect(
      screen.getByLabelText("Effective range start"),
    ).not.toHaveTextContent(AFTER);
  });
});

describe("KnowledgeDateRangeV2 histogram coverage", () => {
  const DOCS: Record<string, number> = {
    "2024-02-15": 4,
    "2024-03-10": 2,
    "2024-05-05": 7,
    "2024-06-19": 1,
  };

  beforeEach(() => {
    histogramRequests = [];
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2024, 5, 20, 12));
  });
  afterEach(() => vi.useRealTimers());

  it("covers both quarters on June 20 and counts documents in the omitted months", async () => {
    const quarterHandler = http.get(
      "/api/files/upload-histogram",
      ({ request }) => {
        const url = new URL(request.url);
        histogramRequests.push(url);
        const from = new Date(url.searchParams.get("start") ?? "");
        const days = Object.fromEntries(
          Object.entries(DOCS).filter(([key]) => {
            const [y, m, d] = key.split("-").map(Number);
            return new Date(y, m - 1, d) >= from;
          }),
        );
        return HttpResponse.json({ total: 14, days });
      },
    );
    renderWithProviders(<KnowledgeDateRangeFilter />, {
      providers: ["auth", "knowledgeFilter"],
      auth: withAuth(authPresets.admin, {
        me: { run_mode: "oss", date_range_v2: true },
      }),
      handlers: [quarterHandler],
    });
    await click(
      await screen.findByRole("button", { name: /filter by date range/i }),
    );

    const last = await screen.findByRole("button", { name: /^Last quarter/ });
    const current = screen.getByRole("button", { name: /^This quarter/ });
    await waitFor(() => {
      expect(within(last).getByText("6")).toBeInTheDocument(); // Jan-Mar
      expect(within(current).getByText("8")).toBeInTheDocument(); // Apr-Jun 20
    });

    const requestStarts = histogramRequests.map(
      (u) => new Date(u.searchParams.get("start") ?? ""),
    );
    expect(requestStarts.some((d) => d <= new Date(2024, 0, 1))).toBe(true);
    const cap = new Date(2024, 5, 20);
    cap.setDate(cap.getDate() - MAX_HISTOGRAM_DAYS - 1);
    for (const d of requestStarts) expect(d >= cap).toBe(true);
  });

  it("reports a count as unavailable when the window starts after the range", () => {
    const range = { from: new Date(2024, 0, 1), to: new Date(2024, 2, 31) };
    expect(
      countWithinCoverage({ "2024-02-15": 4 }, range, new Date(2024, 3, 1)),
    ).toBeNull();
    expect(
      countWithinCoverage({ "2024-02-15": 4 }, range, new Date(2024, 0, 1)),
    ).toBe(4);
  });
});

describe("KnowledgeDateRangeV2 saved time zone", () => {
  const LA = "America/Los_Angeles";
  const originalTZ = process.env.TZ;

  beforeEach(() => {
    process.env.TZ = "Europe/London";
    histogramRequests = [];
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2024, 5, 20, 12));
  });
  afterEach(() => {
    vi.useRealTimers();
    if (originalTZ === undefined) delete process.env.TZ;
    else process.env.TZ = originalTZ;
  });

  const saved = {
    id: "f1",
    name: "f1",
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
        created_after: "2024-06-10T07:00:00.000Z",
        created_before: "2024-06-14T06:59:59.999999Z",
      },
      date_range_context: {
        from: "2024-06-10",
        to: "2024-06-13",
        timezone: LA,
      },
    }),
  };

  function SavedProbe() {
    const ctx = useKnowledgeFilter();
    // biome-ignore lint/correctness/useExhaustiveDependencies: select once
    useEffect(() => ctx.setSelectedFilter(saved), []);
    return (
      <>
        <KnowledgeDateRangeFilter />
        <output aria-label="Effective range start">
          {ctx.effectiveDateRange.createdAfter ?? "none"}
        </output>
      </>
    );
  }

  it("counts an unchanged saved range in its saved zone, then the viewer's once edited", async () => {
    renderWithProviders(<SavedProbe />, {
      providers: ["auth", "knowledgeFilter"],
      auth: withAuth(authPresets.admin, {
        me: { run_mode: "oss", date_range_v2: true },
      }),
      handlers: [histogramHandler],
    });
    await waitFor(() =>
      expect(screen.getByLabelText("Effective range start")).toHaveTextContent(
        "2024-06-10T07:00:00.000Z",
      ),
    );

    await click(await screen.findByRole("button", { name: /Jun/ }));
    await waitFor(() => expect(histogramRequests.length).toBeGreaterThan(0));
    // Quick presets are viewer-local days, so they count in the viewer's zone.
    expect(histogramRequests[0].searchParams.get("tz")).toBe("Europe/London");

    // The custom calendar shows the unedited saved range in its saved zone.
    histogramRequests = [];
    await click(await screen.findByText("Custom range"));
    await waitFor(() => expect(histogramRequests.length).toBeGreaterThan(0));
    const first = histogramRequests.at(-1)?.searchParams as URLSearchParams;
    expect(first.get("tz")).toBe(LA);
    expect(new Date(first.get("start") ?? "").getTime()).toBeLessThanOrEqual(
      new Date("2024-06-10T07:00:00.000Z").getTime(),
    );

    // Applying without edits must leave the saved bounds alone.
    await click(await screen.findByRole("button", { name: "Apply filter" }));
    expect(screen.getByLabelText("Effective range start")).toHaveTextContent(
      "2024-06-10T07:00:00.000Z",
    );

    // Editing switches counting to the viewer's zone.
    await click(await screen.findByRole("button", { name: /Jun/ }));
    histogramRequests = [];
    await click(await screen.findByText("Custom range"));
    // The 15th appears once in the June grid (outside days only span 1-6 and 25-31).
    const june = within(screen.getByRole("grid"));
    await click(june.getByRole("gridcell", { name: "15" }));
    await waitFor(() => expect(histogramRequests.length).toBeGreaterThan(0));
    expect(histogramRequests.at(-1)?.searchParams.get("tz")).toBe(
      "Europe/London",
    );
  });

  it("discards an unapplied custom draft on Back and keeps the saved preset count unavailable", async () => {
    // Saved in LA as exactly "Today" (June 20), so the Today preset matches it.
    const today = {
      ...saved,
      query_data: JSON.stringify({
        ...JSON.parse(saved.query_data),
        filters: {
          ...JSON.parse(saved.query_data).filters,
          created_after: "2024-06-20T07:00:00.000Z",
          created_before: "2024-06-21T06:59:59.999999Z",
        },
        date_range_context: {
          from: "2024-06-20",
          to: "2024-06-20",
          timezone: LA,
        },
      }),
    };
    function Probe2() {
      const ctx = useKnowledgeFilter();
      // biome-ignore lint/correctness/useExhaustiveDependencies: select once
      useEffect(() => ctx.setSelectedFilter(today), []);
      return <KnowledgeDateRangeFilter />;
    }
    renderWithProviders(<Probe2 />, {
      providers: ["auth", "knowledgeFilter"],
      auth: withAuth(authPresets.admin, {
        me: { run_mode: "oss", date_range_v2: true },
      }),
      handlers: [histogramHandler],
    });

    await click(await screen.findByRole("button", { name: /Jun/ }));
    const todayRow = await screen.findByRole("button", { name: /^Today/ });
    expect(within(todayRow).getByText("–")).toBeInTheDocument();

    // Edit the draft in Custom range, then go Back without applying.
    await click(await screen.findByText("Custom range"));
    await click(
      within(screen.getByRole("grid")).getByRole("gridcell", { name: "15" }),
    );
    await click(screen.getByRole("button", { name: "Back" }));

    // The abandoned edit must not change what Quick ranges shows.
    const after = await screen.findByRole("button", { name: /^Today/ });
    expect(within(after).getByText("–")).toBeInTheDocument();

    // Re-entering Custom range starts from the applied range, not the old draft.
    await click(screen.getByText("Custom range"));
    expect(
      within(screen.getByRole("grid")).getByRole("gridcell", { name: "20" }),
    ).toHaveAttribute("aria-selected", "true");
    expect(
      within(screen.getByRole("grid")).getByRole("gridcell", { name: "15" }),
    ).not.toHaveAttribute("aria-selected", "true");
  });
});
