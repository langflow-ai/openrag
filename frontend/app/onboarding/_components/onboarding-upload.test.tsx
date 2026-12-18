import { HttpResponse, http } from "msw";
import { toast } from "sonner";
import { expect, it, vi } from "vitest";
import {
  renderWithProviders,
  screen,
  userEvent,
  waitFor,
} from "@/test-utils/render";
import OnboardingUpload from "./onboarding-upload";

vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));
async function upload(outcome: "success" | "rejected" | "failed" = "success") {
  const user = userEvent.setup();
  const onComplete = vi.fn();
  renderWithProviders(<OnboardingUpload onComplete={onComplete} />, {
    providers: ["auth", "brand", "tooltip", "chat", "task"],
    handlers: [
      http.post("/api/nudges", () =>
        HttpResponse.json({ response: "Welcome" }),
      ),
      http.get("/api/upload_options", () =>
        HttpResponse.json({ max_upload_mb: 10 }),
      ),
      http.post("/api/router/upload_ingest", () =>
        outcome === "rejected"
          ? HttpResponse.json({ error: "Invalid document" }, { status: 400 })
          : HttpResponse.json({ task_id: "upload-1" }),
      ),
      http.get("/api/tasks/enhanced", () =>
        HttpResponse.json({
          tasks: [
            {
              task_id: "upload-1",
              status: outcome === "failed" ? "failed" : "completed",
              files: {},
            },
          ],
        }),
      ),
    ],
  });
  await user.upload(
    await screen.findByLabelText("Add a document"),
    new File(["Hello"], "hello.txt", { type: "text/plain" }),
  );
  return onComplete;
}
it("finishes ingestion without an error notification", async () => {
  const onComplete = await upload();
  await waitFor(() => expect(onComplete).toHaveBeenCalledOnce(), {
    timeout: 3500,
  });
  expect(toast.error).not.toHaveBeenCalled();
});
it("shows the upload error toast with the server reason and allows retry", async () => {
  const onComplete = await upload("rejected");
  await waitFor(() =>
    expect(toast.error).toHaveBeenCalledWith(
      "Document upload failed",
      expect.objectContaining({ description: "Invalid document" }),
    ),
  );
  expect(
    await screen.findByRole("button", { name: "Add a document" }),
  ).toBeEnabled();
  expect(onComplete).not.toHaveBeenCalled();
});

it("explains an ingestion failure when the task has no error detail", async () => {
  const onComplete = await upload("failed");
  expect(
    await screen.findByText(
      "Document ingestion failed. Please try again.",
      {},
      { timeout: 2500 },
    ),
  ).toBeInTheDocument();
  expect(onComplete).not.toHaveBeenCalled();
});
