import { HttpResponse, http } from "msw";
import { describe, expect, it, vi } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { ComponentLogsModal } from "./logs-modal";

function renderModal(response: () => Response) {
  return renderWithProviders(
    <ComponentLogsModal
      component="backend"
      displayName="Backend"
      open
      onOpenChange={vi.fn()}
    />,
    { handlers: [http.get("/api/status/backend/logs", response)] },
  );
}

describe("ComponentLogsModal", () => {
  it("lists entries with their time, to the second, and a count", async () => {
    renderModal(() =>
      HttpResponse.json({
        component: "backend",
        entries: [
          {
            timestamp: "2026-01-10T15:04:27Z",
            level: "error",
            message: "Index missing",
            detail: "documents",
          },
        ],
      }),
    );

    expect(screen.getByText("Backend — Logs")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
    expect(await screen.findByText("Index missing")).toBeInTheDocument();
    expect(screen.getByText("3:04:27 PM")).toBeInTheDocument();
    expect(screen.getByText("1 entry (most recent 100)")).toBeInTheDocument();
  });

  it("says when there are no entries", async () => {
    renderModal(() => HttpResponse.json({ component: "backend", entries: [] }));

    expect(
      await screen.findByText("No log entries recorded yet."),
    ).toBeInTheDocument();
    expect(screen.getByText("0 entries (most recent 100)")).toBeInTheDocument();
  });

  it("shows the error when logs fail to load", async () => {
    renderModal(() => HttpResponse.json({ detail: "gone" }, { status: 500 }));

    // The query retries once before it reports the error.
    expect(
      await screen.findByText("gone", {}, { timeout: 4000 }),
    ).toBeInTheDocument();
  });
});
