import { expect, it, vi } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { AnimatedProviderSteps } from "./animated-provider-steps";

it.each([
  [1000, "1.0 second"],
  [1250, "1.3 seconds"],
] as const)("formats %i milliseconds", (elapsed, label) => {
  const now = vi.spyOn(Date, "now").mockReturnValue(100000);
  try {
    renderWithProviders(
      <AnimatedProviderSteps
        currentStep={1}
        steps={["Setup"]}
        setCurrentStep={vi.fn()}
        isCompleted
        processingStartTime={100000 - elapsed}
      />,
    );
    expect(screen.getByText("Initialized in " + label)).toBeInTheDocument();
  } finally {
    now.mockRestore();
  }
});
