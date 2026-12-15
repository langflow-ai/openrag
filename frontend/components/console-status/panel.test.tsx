import { HttpResponse, http } from "msw";
import { describe, expect, it, vi } from "vitest";
import { authPresets } from "@/test-utils/fixtures/auth";
import { makeSettings } from "@/test-utils/fixtures/settings";
import { renderWithProviders, screen } from "@/test-utils/render";
import { ConsoleStatusPanel } from "./panel";

function statusHandler(components: object[]) {
  return http.get("/api/status", () =>
    HttpResponse.json({
      overall_status: "healthy",
      checked_at: new Date().toISOString(),
      components,
    }),
  );
}

function renderPanel(handlers: ReturnType<typeof http.get>[]) {
  return renderWithProviders(<ConsoleStatusPanel isOpen onClose={vi.fn()} />, {
    providers: ["auth", "chat"],
    // RBAC off, so provider health is allowed.
    auth: authPresets.rbacDisabled,
    handlers,
  });
}

describe("ConsoleStatusPanel", () => {
  it("summarises component states and lists the cards", async () => {
    renderPanel([
      statusHandler([
        {
          name: "backend",
          display_name: "Backend",
          status: "healthy",
          required: true,
        },
      ]),
      // Provider health only runs once providers are set up.
      http.get("/api/settings", () =>
        HttpResponse.json(makeSettings({ edited: true })),
      ),
      // No message, so the card falls back to the translated text.
      http.get("/api/provider/health", () =>
        HttpResponse.json({
          status: "unhealthy",
          message: "",
          provider: "openai",
        }),
      ),
    ]);

    expect(screen.getByText("Console Status")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Close console status" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(await screen.findByText("Backend")).toBeInTheDocument();
    // The provider card comes from provider health, in the UI language.
    expect(await screen.findByText("Model Providers")).toBeInTheDocument();
    expect(screen.getByText("Provider validation failed")).toBeInTheDocument();
    for (const state of ["Healthy", "Unhealthy", "Degraded", "Unknown"]) {
      expect(screen.getAllByText(state).length).toBeGreaterThan(0);
    }
    expect(
      screen.getByText(/^Last updated: \d{1,2}:\d{2}:\d{2}\s?[AP]M$/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Refresh All" }),
    ).toBeInTheDocument();
  });

  it("says when the status API returns no components", async () => {
    renderPanel([statusHandler([])]);

    expect(
      await screen.findByText("No components returned by status API."),
    ).toBeInTheDocument();
  });

  it("shows the error when status fails to load", async () => {
    renderPanel([
      http.get("/api/status", () =>
        HttpResponse.json({ detail: "down" }, { status: 500 }),
      ),
    ]);

    // The query retries once before it reports the error.
    expect(
      await screen.findByText("down", {}, { timeout: 4000 }),
    ).toBeInTheDocument();
  });
});
