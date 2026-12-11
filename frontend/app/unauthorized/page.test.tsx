import { describe, expect, it } from "vitest";
import { authPresets, withAuth } from "@/test-utils/fixtures/auth";
import { renderWithProviders, screen } from "@/test-utils/render";
import UnauthorizedPage from "./page";

describe("UnauthorizedPage", () => {
  it("asks a signed-out user to sign in", async () => {
    renderWithProviders(<UnauthorizedPage />, {
      providers: ["auth"],
      auth: authPresets.unauthenticated,
    });

    expect(screen.getByText("Loading...")).toBeInTheDocument();
    expect(
      await screen.findByText("Authentication Required"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/You do not have permission to access this page/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });

  it("points an IBM tenant at watsonx.data", async () => {
    renderWithProviders(<UnauthorizedPage />, {
      providers: ["auth"],
      auth: withAuth(authPresets.ibmAuthMode, {
        me: { authenticated: false, user: null },
        usersMe: null,
      }),
    });

    expect(
      await screen.findByText(/accessing OpenRAG through IBM watsonx.data/),
    ).toBeInTheDocument();
  });
});
