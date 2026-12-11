import { describe, expect, it } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { FilesToDeleteList } from "./format-files-to-delete";

const files = (n: number) =>
  Array.from({ length: n }, (_, i) => ({ filename: `file-${i}.pdf` }));

describe("FilesToDeleteList", () => {
  it("lists every file when they all fit", () => {
    renderWithProviders(<FilesToDeleteList files={files(2)} />);

    expect(screen.getAllByRole("listitem")).toHaveLength(2);
    expect(screen.queryByText(/more document/)).toBeNull();
  });

  it("says how many files are hidden, in the singular", () => {
    renderWithProviders(<FilesToDeleteList files={files(6)} />);

    expect(screen.getByText("… and 1 more document")).toBeInTheDocument();
  });

  it("says how many files are hidden, in the plural", () => {
    renderWithProviders(<FilesToDeleteList files={files(4)} maxVisible={1} />);

    expect(screen.getByText("… and 3 more documents")).toBeInTheDocument();
  });
});
