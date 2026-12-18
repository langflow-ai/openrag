import { expect, it } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { OnboardingBlocked } from "./onboarding-blocked";

it("tells non-admins who can finish setup", () => {
  renderWithProviders(<OnboardingBlocked />);
  expect(
    screen.getByRole("heading", { name: "OpenRAG isn't set up yet" }),
  ).toBeInTheDocument();
  expect(screen.getByText(/An admin needs to finish/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
});
