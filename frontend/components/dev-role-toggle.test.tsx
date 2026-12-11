import { HttpResponse, http } from "msw";
import { toast } from "sonner";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  renderWithProviders,
  screen,
  userEvent,
  waitFor,
} from "@/test-utils/render";
import { DevRoleToggle } from "./dev-role-toggle";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock("@/lib/brand", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/brand")>()),
  IBM_THEME_DEV: true,
}));
vi.mock("@/contexts/brand-context", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/contexts/brand-context")>()),
  useBrand: () => ({ brand: "ibm", setBrand: vi.fn() }),
}));
vi.mock("@/contexts/auth-context", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/contexts/auth-context")>()),
  useAuth: () => ({
    roles: ["admin"],
    isAuthenticated: true,
    isNoAuthMode: false,
    refreshPermissions: vi.fn().mockResolvedValue(undefined),
  }),
}));

describe("DevRoleToggle", () => {
  beforeEach(() => {
    vi.mocked(toast.success).mockReset();
    vi.mocked(toast.error).mockReset();
  });

  it("names each role and confirms a switch", async () => {
    renderWithProviders(<DevRoleToggle />, {
      handlers: [
        http.post("/api/users/me/dev-role", () =>
          HttpResponse.json({ role: "viewer" }),
        ),
      ],
    });

    expect(
      screen.getByTitle("Dev only: switch RBAC role for UI testing"),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Viewer" }));

    await waitFor(() => {
      expect(toast.success).toHaveBeenCalledWith("Switched to Viewer");
    });
  });

  it("falls back to the status when the backend gives no reason", async () => {
    renderWithProviders(<DevRoleToggle />, {
      handlers: [
        http.post("/api/users/me/dev-role", () =>
          HttpResponse.json({}, { status: 503 }),
        ),
      ],
    });

    await userEvent.click(screen.getByRole("button", { name: "Developer" }));

    await waitFor(() => {
      expect(toast.error).toHaveBeenCalledWith("Failed to set role (503)");
    });
  });

  it("shows the backend's reason when it gives one", async () => {
    renderWithProviders(<DevRoleToggle />, {
      handlers: [
        http.post("/api/users/me/dev-role", () =>
          HttpResponse.json({ detail: "Not in dev mode" }, { status: 403 }),
        ),
      ],
    });

    await userEvent.click(screen.getByRole("button", { name: "User" }));

    await waitFor(() => {
      expect(toast.error).toHaveBeenCalledWith("Not in dev mode");
    });
  });
});
