import type { CatalogModel } from "./catalog-models";

export const MODELS_PER_PROVIDER = 3;

export const PRIMARY_CAPABILITIES = [
  "function_calling",
  "vision",
  "reasoning",
] as const;

export const SECONDARY_CAPABILITIES = [
  "structured_output",
  "prompt_caching",
  "pdf_input",
  "web_search",
  "audio_input",
  "computer_use",
  "parallel_tools",
] as const;

export const ALL_CAPABILITIES = [
  ...PRIMARY_CAPABILITIES,
  ...SECONDARY_CAPABILITIES,
];

export type ModelCapability = (typeof ALL_CAPABILITIES)[number];

export function supports(model: CatalogModel, capability: ModelCapability) {
  return model.capabilities?.includes(capability) ?? false;
}
