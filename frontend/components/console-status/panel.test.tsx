import { HttpResponse, http } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { ConsoleStatusPanel } from "./panel";

let mockProviderHealth: object | undefined;

vi.mock("@/app/api/queries/useProviderHealthQuery", () => ({
  useProviderHealthQuery: () => ({
    data: mockProviderHealth,
    refetch: vi.fn(),
    isFetching: false,
    dataUpdatedAt: 0,
    isEnabled: true,
  }),
}));

describe("ConsoleStatusPanel", () => {
  beforeEach(() => {
    mockProviderHealth = {
      status: "unhealthy",
      message: "",
      provider: "openai",
    };
  });

  it("summarises component states and lists the cards", async () => {
    renderWithProviders(<ConsoleStatusPanel isOpen onClose={vi.fn()} />, {
      handlers: [
        http.get("/api/status", () =>
          HttpResponse.json({
            overall_status: "healthy",
            checked_at: new Date().toISOString(),
            components: [
              {
                name: "backend",
                display_name: "Backend",
                status: "healthy",
                required: true,
              },
            ],
          }),
        ),
      ],
    });

    expect(screen.getByText("Console Status")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Close console status" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(await screen.findByText("Backend")).toBeInTheDocument();
    // The provider card comes from provider health, in the UI language.
    expect(screen.getByText("Model Providers")).toBeInTheDocument();
    expect(screen.getByText("Provider validation failed")).toBeInTheDocument();
    for (const state of ["Healthy", "Unhealthy", "Degraded", "Unknown"]) {
      expect(screen.getAllByText(state).length).toBeGreaterThan(0);
    }
    expect(screen.getByText(/^Last updated: /)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Refresh All" }),
    ).toBeInTheDocument();
  });

  it("says when the status API returns no components", async () => {
    mockProviderHealth = undefined;
    renderWithProviders(<ConsoleStatusPanel isOpen onClose={vi.fn()} />, {
      handlers: [
        http.get("/api/status", () =>
          HttpResponse.json({
            overall_status: "healthy",
            checked_at: new Date().toISOString(),
            components: [],
          }),
        ),
      ],
    });

    expect(
      await screen.findByText("No components returned by status API."),
    ).toBeInTheDocument();
  });

  it("shows the error when status fails to load", async () => {
    renderWithProviders(<ConsoleStatusPanel isOpen onClose={vi.fn()} />, {
      handlers: [
        http.get("/api/status", () =>
          HttpResponse.json({ detail: "down" }, { status: 500 }),
        ),
      ],
    });

    expect(
      await screen.findByText("down", {}, { timeout: 4000 }),
    ).toBeInTheDocument();
  });
});
