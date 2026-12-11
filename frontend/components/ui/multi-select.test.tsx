import { describe, expect, it, vi } from "vitest";
import { renderWithProviders, screen, userEvent } from "@/test-utils/render";
import { MultiSelect } from "./multi-select";

const options = [
  { value: "a", label: "Alpha" },
  { value: "b", label: "Beta" },
];

describe("MultiSelect", () => {
  it("shows the default placeholder when nothing is selected", () => {
    renderWithProviders(
      <MultiSelect options={options} value={[]} onValueChange={vi.fn()} />,
    );

    expect(screen.getByRole("combobox")).toHaveTextContent("Select items...");
  });

  it("shows the default All label when everything is selected", () => {
    renderWithProviders(
      <MultiSelect options={options} value={["*"]} onValueChange={vi.fn()} />,
    );

    expect(screen.getByRole("combobox")).toHaveTextContent("All");
  });

  it("counts the selection with the default label", () => {
    renderWithProviders(
      <MultiSelect
        options={options}
        value={["a", "b"]}
        onValueChange={vi.fn()}
      />,
    );

    expect(screen.getByRole("combobox")).toHaveTextContent("2 selected");
  });

  it("counts the selection with the caller's label", () => {
    renderWithProviders(
      <MultiSelect
        options={options}
        value={["a", "b"]}
        onValueChange={vi.fn()}
        selectedCountLabel={(count) => `${count} sources`}
      />,
    );

    expect(screen.getByRole("combobox")).toHaveTextContent("2 sources");
  });

  it("shows the search placeholder and the empty state", async () => {
    renderWithProviders(
      <MultiSelect
        options={options}
        value={[]}
        onValueChange={vi.fn()}
        showAllOption={false}
      />,
    );

    await userEvent.click(screen.getByRole("combobox"));
    const search = screen.getByPlaceholderText("Search options...");
    await userEvent.type(search, "zzz");

    expect(screen.getByText("No items found.")).toBeInTheDocument();
  });
});
