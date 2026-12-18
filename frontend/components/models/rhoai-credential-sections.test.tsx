import { expect, it } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { RhoaiCredentialSections } from "./rhoai-credential-sections";

it("explains when the chat endpoint can serve embeddings", () => {
  renderWithProviders(
    <RhoaiCredentialSections
      fields={["embedding_api_base", "ssl_verify"].map((key) => ({
        key,
        label: key,
        field_type: "text",
        required: false,
      }))}
      openByDefault={{ embeddings: true, advanced: false }}
      renderField={() => null}
    />,
  );
  expect(
    screen.getByRole("button", { name: "Embeddings" }),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "Advanced settings" }),
  ).toBeInTheDocument();
  expect(screen.getByText(/Leave endpoint blank/)).toBeInTheDocument();
});
