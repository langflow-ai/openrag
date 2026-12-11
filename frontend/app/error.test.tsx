import { describe, expect, it, vi } from "vitest";
import { renderWithProviders, screen, userEvent } from "@/test-utils/render";
import ErrorPage from "./error";

describe("ErrorPage", () => {
  it("explains a rendering error and resets", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const reset = vi.fn();
    const error = Object.assign(new Error("boom"), { digest: "abc123" });
    renderWithProviders(<ErrorPage error={error} reset={reset} />);

    expect(screen.getByText("Component rendering error")).toBeInTheDocument();
    expect(screen.getByText("Error ID: abc123")).toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: "Reset Component" }),
    );

    expect(reset).toHaveBeenCalledOnce();
  });

  it("explains a chunk load error and offers a reload", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const error = Object.assign(new Error("Loading chunk 12 failed"), {
      name: "ChunkLoadError",
    });
    renderWithProviders(<ErrorPage error={error} reset={vi.fn()} />);

    expect(screen.getByText("Application loading error")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Reload Page" }),
    ).toBeInTheDocument();
  });
});
