import { describe, expect, it } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { BrandSwitcher } from "./brand-switcher";

describe("BrandSwitcher", () => {
  it("offers both brands", async () => {
    renderWithProviders(<BrandSwitcher />, { providers: ["brand"] });

    expect(
      await screen.findByRole("button", { name: "OSS" }),
    ).toBeInTheDocument();
    expect(
      await screen.findByRole("button", { name: "IBM" }),
    ).toBeInTheDocument();
  });
});
