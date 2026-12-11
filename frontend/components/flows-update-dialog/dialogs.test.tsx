import { describe, expect, it, vi } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";
import { AdminUpdateDialog } from "./admin-update-dialog";
import { NonAdminUpdateDialog } from "./non-admin-update-dialog";
import { SkipUpdateConfirmDialog } from "./skip-update-confirm-dialog";
import { UpdateWithoutBackupDialog } from "./update-without-backup-dialog";

const adminProps = {
  open: true,
  errorMessage: null,
  backupCustom: true,
  isOnboarding: false,
  isUpdating: false,
  isBusy: false,
  onClose: vi.fn(),
  onBackupCustomChange: vi.fn(),
  onSkip: vi.fn(),
  onUpdate: vi.fn(),
};

describe("AdminUpdateDialog", () => {
  it("explains the update and offers a backup", () => {
    renderWithProviders(<AdminUpdateDialog {...adminProps} />);

    expect(screen.getByText("Update Langflow flows")).toBeInTheDocument();
    expect(
      screen.getByLabelText("Back up my flows before updating"),
    ).toBeChecked();
    expect(
      screen.getByRole("button", { name: "Skip update" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Update" })).toBeInTheDocument();
  });

  it("shows the error and progress, and hides Skip during onboarding", () => {
    renderWithProviders(
      <AdminUpdateDialog
        {...adminProps}
        errorMessage="Langflow is down"
        isOnboarding
        isUpdating
      />,
    );

    expect(screen.getByText("Update Failed")).toBeInTheDocument();
    expect(screen.getByText("Langflow is down")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Skip update" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Updating..." }),
    ).toBeInTheDocument();
  });
});

describe("NonAdminUpdateDialog", () => {
  it("tells the user an administrator must act", () => {
    renderWithProviders(
      <NonAdminUpdateDialog open onClose={vi.fn()} onDismiss={vi.fn()} />,
    );

    expect(
      screen.getByText("Langflow flow updates available"),
    ).toBeInTheDocument();
    expect(screen.getByText("Updates Available")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Understood" }),
    ).toBeInTheDocument();
  });
});

describe("SkipUpdateConfirmDialog", () => {
  const props = {
    open: true,
    isBusy: false,
    onOpenChange: vi.fn(),
    onUpdate: vi.fn(),
    onDismiss: vi.fn(),
  };

  it("warns about skipping", () => {
    renderWithProviders(
      <SkipUpdateConfirmDialog {...props} isDismissing={false} />,
    );

    expect(screen.getByText("Skip the Langflow update")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Update" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Skip update" }),
    ).toBeInTheDocument();
  });

  it("shows progress while skipping", () => {
    renderWithProviders(<SkipUpdateConfirmDialog {...props} isDismissing />);

    expect(
      screen.getByRole("button", { name: "Skipping..." }),
    ).toBeInTheDocument();
  });
});

describe("UpdateWithoutBackupDialog", () => {
  const props = {
    open: true,
    onOpenChange: vi.fn(),
    onBackupAndUpdate: vi.fn(),
    onContinueWithoutBackup: vi.fn(),
  };

  it("offers a backup or continuing without one", () => {
    renderWithProviders(
      <UpdateWithoutBackupDialog
        {...props}
        isUpdating={false}
        isUpdatingWithBackup={null}
      />,
    );

    expect(screen.getByText("Update without a backup")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Back up my flows" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Continue without backup" }),
    ).toBeInTheDocument();
  });

  it("shows progress on the button that started the update", () => {
    renderWithProviders(
      <UpdateWithoutBackupDialog
        {...props}
        isUpdating
        isUpdatingWithBackup={false}
      />,
    );

    expect(
      screen.getByRole("button", { name: "Back up my flows" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Updating..." })).toBeDisabled();
  });
});
