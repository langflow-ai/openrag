import { expect, it } from "vitest";
import en from "@/messages/en";
import { renderWithProviders, screen, userEvent } from "@/test-utils/render";
import { CapabilityStrip } from "./capability-strip";
import { ModelFeatures } from "./model-features";

it("shows capability hints, token limits, retirement and per-million prices", async () => {
  const user = userEvent.setup();
  const model = {
    model: "Example",
    capabilities: ["vision"],
    max_input_tokens: 16000,
    input_cost_per_token: 0.0000005,
    output_cost_per_token: 0.000002,
    cache_read_input_token_cost: 0,
    deprecation_date: "2028-01-01",
  };
  renderWithProviders(
    <>
      <CapabilityStrip model={model} />
      <ModelFeatures model={model} providerName="Example provider" />
    </>,
  );
  expect(screen.getByTitle("Vision: supported")).toBeInTheDocument();
  expect(screen.getByTitle("Accepts images")).toHaveTextContent("Vision");
  expect(screen.getByText("16K")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "View details" }));
  for (const text of [
    "16,000",
    "$0.500 /M",
    "$2.00 /M",
    "Free /M",
    "Retires Jan 1, 2028.",
    "Cached input",
    "Max output",
  ])
    expect(screen.getByText(text)).toBeInTheDocument();
  expect(
    screen.getByText(/does not advertise function calling/),
  ).toBeInTheDocument();
});

it("uses the selected locale for labels, token counts and calendar dates", async () => {
  const user = userEvent.setup();
  renderWithProviders(
    <ModelFeatures
      providerName="Example"
      model={{
        model: "Test",
        max_input_tokens: 16000,
        deprecation_date: "2028-01-01",
      }}
    />,
    {
      i18n: {
        locale: "fr",
        timeZone: "America/Chicago",
        messages: {
          ...en,
          models: {
            ...en.models,
            viewDetails: "Voir les détails",
            retires: "Retrait le {date}.",
          },
        },
      },
    },
  );
  await user.click(screen.getByRole("button", { name: "Voir les détails" }));
  expect(screen.getByText("16 000")).toBeInTheDocument();
  expect(screen.getByText("Retrait le 1 janv. 2028.")).toBeInTheDocument();
});
