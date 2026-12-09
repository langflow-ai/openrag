import { describe, expect, it } from "vitest";
import { filterScopeBadge } from "./knowledge-filter-list";

const queryData = (filters: Record<string, unknown>) =>
  JSON.stringify({ query: "", filters });

describe("filterScopeBadge", () => {
  it("says All sources for a filter with no source or membership limit", () => {
    expect(filterScopeBadge(queryData({ data_sources: ["*"] }))).toBe(
      "All sources",
    );
  });

  it("counts the sources a filter is limited to", () => {
    expect(filterScopeBadge(queryData({ data_sources: ["a.pdf"] }))).toBe(
      "1 source",
    );
    expect(filterScopeBadge(queryData({ data_sources: ["a", "b"] }), 5)).toBe(
      "5 sources",
    );
  });

  // Regression (MF-63): a collection filter has every source allowed, so it
  // used to read "All sources" and look unscoped.
  it("shows a collection filter as scoped to its members", () => {
    expect(
      filterScopeBadge(
        queryData({ data_sources: ["*"], labels: ["collection:f1"] }),
      ),
    ).toBe("Collection");
    expect(
      filterScopeBadge(
        queryData({ data_sources: ["a.pdf"], labels: ["collection:f1"] }),
      ),
    ).toBe("Collection · 1 source");
  });

  it("treats missing sources as all sources", () => {
    expect(filterScopeBadge(queryData({}))).toBe("All sources");
  });
});
