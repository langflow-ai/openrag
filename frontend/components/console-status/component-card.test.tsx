import { HttpResponse, http } from "msw";
import { toast } from "sonner";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ComponentStatus } from "@/app/api/queries/useConsoleStatusQuery";
import {
  renderWithProviders,
  screen,
  userEvent,
  waitFor,
} from "@/test-utils/render";
import { ComponentCard } from "./component-card";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const backend: ComponentStatus = {
  name: "backend",
  display_name: "Backend",
  status: "degraded",
  required: true,
  latency_ms: 42,
  version: "1.2.3",
  message: "Slow",
  checked_at: new Date().toISOString(),
  build: {
    git_sha: "0123456789abcdef",
    build_time: "2026-01-01",
    image: "openrag/backend",
    image_digest: "sha256:0123456789abcdefghijklmnop",
  },
};

describe("ComponentCard", () => {
  beforeEach(() => {
    vi.mocked(toast.error).mockReset();
  });

  it("shows the summary and, when expanded, the details", async () => {
    renderWithProviders(<ComponentCard component={backend} />);

    expect(screen.getByText("Backend")).toBeInTheDocument();
    expect(screen.getByText("Degraded")).toBeInTheDocument();
    expect(screen.getByText("• v1.2.3")).toBeInTheDocument();
    expect(screen.getByText("42ms")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { expanded: false }));

    expect(screen.getByText("Last Sync")).toBeInTheDocument();
    expect(screen.getByText("just now")).toBeInTheDocument();
    expect(screen.getByText("Response Time")).toBeInTheDocument();
    expect(screen.getByText("Git SHA")).toBeInTheDocument();
    expect(screen.getByText("0123456789ab")).toBeInTheDocument();
    expect(screen.getByText("Build Time")).toBeInTheDocument();
    expect(screen.getByText("Image")).toBeInTheDocument();
    expect(screen.getByText("Digest")).toBeInTheDocument();
    expect(screen.getByText("sha256:0123456789abc…")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Debug this component" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Logs" })).toBeInTheDocument();
  });

  it("says when a synthetic card has nothing more to show", async () => {
    renderWithProviders(
      <ComponentCard
        component={{
          name: "providers",
          display_name: "Model Providers",
          status: "unknown",
          required: true,
        }}
      />,
    );

    await userEvent.click(screen.getByRole("button", { expanded: false }));

    expect(
      screen.getByText("No additional details available."),
    ).toBeInTheDocument();
  });

  it("reports a failed sync", async () => {
    renderWithProviders(<ComponentCard component={backend} />, {
      handlers: [
        http.post("/api/status/backend/sync", () =>
          HttpResponse.json({ detail: "busy" }, { status: 500 }),
        ),
      ],
    });

    await userEvent.click(screen.getByRole("button", { expanded: false }));
    await userEvent.click(screen.getByRole("button", { name: "Sync" }));

    await waitFor(() => {
      expect(toast.error).toHaveBeenCalledWith("Sync failed: busy");
    });
  });

  it("syncs without a toast when the sync succeeds", async () => {
    renderWithProviders(<ComponentCard component={backend} />, {
      handlers: [
        http.post("/api/status/backend/sync", () =>
          HttpResponse.json({
            component: "backend",
            ok: true,
            message: "",
            status: backend,
          }),
        ),
      ],
    });

    await userEvent.click(screen.getByRole("button", { expanded: false }));
    await userEvent.click(screen.getByRole("button", { name: "Sync" }));

    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Sync" })).toBeEnabled();
    });
    expect(toast.error).not.toHaveBeenCalled();
  });
});
