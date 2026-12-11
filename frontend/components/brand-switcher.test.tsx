import { describe, expect, it } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { BrandSwitcher } from "./brand-switcher";

describe("BrandSwitcher", () => {
  it("offers both brands", () => {
    renderWithProviders(<BrandSwitcher />, { providers: ["brand"] });

    expect(screen.getByRole("button", { name: "OSS" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "IBM" })).toBeInTheDocument();
  });
});
