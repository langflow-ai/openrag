import { describe, expect, it, vi } from "vitest";
import { renderWithProviders, screen, userEvent } from "@/test-utils/render";
import { DeleteSessionModal } from "./delete-session-modal";

describe("DeleteSessionModal", () => {
  it("names the conversation and confirms", async () => {
    const onConfirm = vi.fn();
    renderWithProviders(
      <DeleteSessionModal
        isOpen
        onClose={vi.fn()}
        onConfirm={onConfirm}
        sessionTitle="Q3 planning"
      />,
    );

    expect(screen.getByText("Delete Conversation")).toBeInTheDocument();
    expect(
      screen.getByText(/Are you sure you want to delete "Q3 planning"\?/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Delete" }));

    expect(onConfirm).toHaveBeenCalledOnce();
  });

  it("shows progress while deleting", () => {
    renderWithProviders(
      <DeleteSessionModal
        isOpen
        onClose={vi.fn()}
        onConfirm={vi.fn()}
        sessionTitle="Q3 planning"
        isDeleting
      />,
    );

    expect(screen.getByRole("button", { name: "Deleting..." })).toBeDisabled();
  });
});
