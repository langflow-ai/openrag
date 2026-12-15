import { describe, expect, it, vi } from "vitest";
import { renderWithProviders, screen, userEvent } from "@/test-utils/render";
import { NumberInput } from "./number-input";

describe("NumberInput", () => {
  it("names the stepper buttons after the field and steps the value", async () => {
    const onChange = vi.fn();
    renderWithProviders(
      <NumberInput
        id="chunk-size"
        label="Chunk size"
        value={5}
        onChange={onChange}
        unit="tokens"
      />,
    );

    await userEvent.click(
      screen.getByRole("button", { name: "Increase Chunk size value" }),
    );
    await userEvent.click(
      screen.getByRole("button", { name: "Decrease Chunk size value" }),
    );

    expect(onChange).toHaveBeenNthCalledWith(1, 6);
    expect(onChange).toHaveBeenNthCalledWith(2, 4);
  });
});
