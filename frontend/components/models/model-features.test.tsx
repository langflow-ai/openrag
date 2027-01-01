import { expect, it } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { ModelFeatures } from "./model-features";
import { getModelLogo, getProviderChrome } from "./model-helpers";

it("keeps the Xindu mark for a GPT model in the picker and details", () => {
  const { logo: Logo, name } = getProviderChrome("xindu");
  renderWithProviders(
    <>
      <Logo />
      {getModelLogo("gpt-6.3-astra", "xindu")}
      <ModelFeatures
        model={{ model: "gpt-6.3-astra" }}
        provider="xindu"
        providerName={name}
      />
    </>,
  );
  const titles = screen.getAllByTitle("Xindu logo");
  expect(titles).toHaveLength(3);
  for (const title of titles) {
    expect(title.parentElement?.querySelector("path")).toHaveAttribute(
      "fill",
      "currentColor",
    );
  }
});
