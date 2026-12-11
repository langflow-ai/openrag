import { describe, expect, it } from "vitest";
import { authPresets } from "@/test-utils/fixtures/auth";
import { renderWithProviders, screen } from "@/test-utils/render";
import LoginPage from "./page";

describe("LoginPage", () => {
  it("shows a loading state, then the sign-in button", async () => {
    renderWithProviders(<LoginPage />, {
      providers: ["auth"],
      auth: authPresets.unauthenticated,
    });

    expect(screen.getByText("Loading...")).toBeInTheDocument();
    expect(await screen.findByText("Welcome to OpenRAG")).toBeInTheDocument();
    expect(screen.getByText("Continue with Google")).toBeInTheDocument();
  });
});
