import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { renderWithProviders, screen, userEvent } from "@/test-utils/render";
import { DoclingHealthBanner } from "./docling-health-banner";

function unhealthy() {
  return http.get("/api/docling/health", () =>
    HttpResponse.json({}, { status: 503 }),
  );
}

describe("DoclingHealthBanner", () => {
  it("warns that ingest is down and explains how to start docling-serve", async () => {
    renderWithProviders(<DoclingHealthBanner />, { handlers: [unhealthy()] });

    expect(
      await screen.findByText(
        "docling-serve native service is stopped. Knowledge ingest is unavailable.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByText("Setup Docling Serve"));

    expect(
      await screen.findByText("Start docling-serve by running:"),
    ).toBeInTheDocument();
    expect(screen.getByText("uv run openrag")).toBeInTheDocument();
    expect(screen.getByText("Start All Services")).toBeInTheDocument();
    expect(screen.getByTitle("Copy to clipboard")).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Close" }).length,
    ).toBeGreaterThan(0);
  });

  it("confirms a copied command", async () => {
    const user = userEvent.setup();
    renderWithProviders(<DoclingHealthBanner />, { handlers: [unhealthy()] });

    await user.click(await screen.findByText("Setup Docling Serve"));
    await user.click(await screen.findByTitle("Copy to clipboard"));

    expect(await screen.findByTitle("Copied!")).toBeInTheDocument();
  });

  it("renders nothing while docling is healthy", async () => {
    const { container } = renderWithProviders(<DoclingHealthBanner />, {
      handlers: [
        http.get("/api/docling/health", () =>
          HttpResponse.json({ status: "healthy" }),
        ),
      ],
    });

    await new Promise((r) => setTimeout(r, 50));
    expect(container).toBeEmptyDOMElement();
  });
});
