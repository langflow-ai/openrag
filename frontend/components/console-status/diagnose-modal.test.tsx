import { HttpResponse, http } from "msw";
import { describe, expect, it, vi } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { ComponentDiagnoseModal } from "./diagnose-modal";

function renderModal(response: () => Response) {
  return renderWithProviders(
    <ComponentDiagnoseModal
      component="opensearch"
      displayName="OpenSearch"
      open
      onOpenChange={vi.fn()}
    />,
    { handlers: [http.get("/api/status/opensearch/diagnose", response)] },
  );
}

describe("ComponentDiagnoseModal", () => {
  it("shows the likely cause, the fix and the endpoint", async () => {
    renderModal(() =>
      HttpResponse.json({
        component: "opensearch",
        likely_cause: "Cluster is red",
        remediation: ["Restart the cluster"],
        target: "https://opensearch:9200",
        last_error: "timeout",
      }),
    );

    expect(screen.getByText("OpenSearch — Debug")).toBeInTheDocument();
    expect(await screen.findByText("Likely cause")).toBeInTheDocument();
    expect(screen.getByText("Cluster is red")).toBeInTheDocument();
    expect(screen.getByText("How to fix")).toBeInTheDocument();
    expect(screen.getByText("Restart the cluster")).toBeInTheDocument();
    expect(screen.getByText(/Endpoint:/)).toBeInTheDocument();
    expect(screen.getByText("https://opensearch:9200")).toHaveClass(
      "font-mono",
    );
  });

  it("shows the error when diagnosis fails", async () => {
    renderModal(() => HttpResponse.json({ detail: "nope" }, { status: 500 }));

    expect(await screen.findByText("nope")).toBeInTheDocument();
  });
});
