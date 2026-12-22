import { HttpResponse, http } from "msw";
import { expect, it, vi } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { AnthropicOnboarding } from "./anthropic-onboarding";
import {
  GenericCredentialInput,
  GenericProviderCredentialFields,
} from "./generic-provider-credential-fields";
import { IBMOnboarding } from "./ibm-onboarding";
import { OllamaOnboarding } from "./ollama-onboarding";
import { OpenAIOnboarding } from "./openai-onboarding";

it.each([
  [AnthropicOnboarding, "Use environment Anthropic API key"],
  [OpenAIOnboarding, "Use environment OpenAI API key"],
  [IBMOnboarding, "Use environment watsonx API key"],
  [
    OllamaOnboarding,
    "No models found. Install embedding and agent models on your Ollama server.",
  ],
] as const)("shows provider guidance %#", async (Form, text) => {
  renderWithProviders(<Form setSettings={vi.fn()} />, {
    providers: ["tooltip"],
    handlers: [
      http.get("/api/models/providers", () =>
        HttpResponse.json({ providers: [] }),
      ),
      http.get("/api/models/ollama", () =>
        HttpResponse.json({ language_models: [], embedding_models: [] }),
      ),
    ],
  });
  expect(await screen.findByText(text)).toBeInTheDocument();
});
it("labels the recommended Azure method and explains saved credentials", () => {
  renderWithProviders(
    <GenericProviderCredentialFields
      provider="azure"
      fields={[
        {
          key: "api_key",
          field_type: "password",
          label: "Key",
          required: true,
        },
      ]}
      azureAuthMethod="api_key"
      onPremAuthMethod=""
      onAzureAuthMethodChange={vi.fn()}
      onOnPremAuthMethodChange={vi.fn()}
      renderField={(field) => (
        <GenericCredentialInput
          key={field.key}
          field={field}
          id="secret"
          value=""
          hasSavedSecret
          needsReentry={false}
          onChange={vi.fn()}
        />
      )}
    />,
    { providers: ["tooltip"] },
  );
  expect(
    screen.getByRole("button", { name: /API key.*Recommended/ }),
  ).toBeInTheDocument();
  expect(screen.getByText(/Leave this blank to keep it/)).toBeInTheDocument();
});
