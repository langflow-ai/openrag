import { describe, expect, it } from "vitest";
import { authPresets } from "@/test-utils/fixtures/auth";
import { renderWithProviders, screen } from "@/test-utils/render";
import { setMockLocation } from "@/test-utils/router";
import { LayoutWrapper } from "./layout-wrapper";

describe("LayoutWrapper", () => {
  it("shows the startup screen while auth and settings load", () => {
    setMockLocation({ pathname: "/chat" });
    renderWithProviders(
      <LayoutWrapper>
        <p>Page content</p>
      </LayoutWrapper>,
      { providers: ["consoleStatus", "chat"], auth: authPresets.admin },
    );

    expect(screen.getByText("Starting OpenRAG...")).toBeInTheDocument();
    expect(screen.queryByText("Page content")).toBeNull();
  });
});
