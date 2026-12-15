import { describe, expect, it } from "vitest";
import en from "@/messages/en";
import { providerHealthToComponent } from "./provider-health";

const t = (key: keyof typeof en.app.consoleStatus.providers) =>
  en.app.consoleStatus.providers[key];

describe("providerHealthToComponent", () => {
  it("labels a healthy provider with translated text", () => {
    const card = providerHealthToComponent(
      {
        status: "healthy",
        message: "",
        provider: "openai",
        embedding_provider: "ollama",
        details: { llm_model: "gpt-4o", embedding_model: "nomic" },
      },
      t,
    );

    expect(card.display_name).toBe("Model Providers");
    expect(card.message).toBe("Providers configured and validated");
    expect(card.metadata).toEqual({
      "LLM provider": "openai",
      "Embedding provider": "ollama",
      "LLM model": "gpt-4o",
      "Embedding model": "nomic",
    });
  });

  it("falls back to a translated failure message", () => {
    const card = providerHealthToComponent(
      { status: "unhealthy", message: "", provider: "openai" },
      t,
    );

    expect(card.status).toBe("unhealthy");
    expect(card.message).toBe("Provider validation failed");
  });
});
