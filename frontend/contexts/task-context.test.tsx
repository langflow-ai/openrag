import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HttpResponse, http } from "msw";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useFailedIngestionsQuery } from "@/app/api/queries/useFailedIngestionsQuery";
import type { Task } from "@/app/api/queries/useGetTasksQuery";
import { TASKS_QUERY_KEY } from "@/app/api/queries/useGetTasksQuery";
import { server } from "@/test-utils/msw/server";
import {
  act,
  createTestQueryClient,
  renderHook,
  renderWithProviders,
  screen,
  userEvent,
  waitFor,
} from "@/test-utils/render";
import { TaskProvider, useTask } from "./task-context";

/**
 * Unit tests for the cancellation-specific mutations and cache updates in
 * TaskProvider:
 *   - cancelTask() transitions the task to "cancelled" in the React Query cache
 *   - cancelFile() marks just the targeted file as failed/cancelled in the cache
 *   - allFailuresAreCancellations suppresses the "Task failed" toast
 *
 * Heavy provider deps (useAuth, useOnboardingState, analytics) are mocked so
 * the test does not spin up the full auth flow.
 */

// Spreads the real module: `@/test-utils/render` imports `AuthProvider` from
// it, and vitest throws at import time if a factory mock drops that export.
vi.mock("@/contexts/auth-context", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/contexts/auth-context")>()),
  useAuth: () => ({ isAuthenticated: true, isNoAuthMode: false }),
}));

vi.mock("@/hooks/use-onboarding-state", () => ({
  useOnboardingState: () => ({ isOnboardingActive: false }),
}));

vi.mock("@/lib/analytics", () => ({
  trackProcessFailure: vi.fn(),
  trackProcessSuccess: vi.fn(),
}));

const toast = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
}));
vi.mock("sonner", () => ({ toast }));

// Suppress the TaskDialog import so we don't need to load Radix portal deps.
vi.mock("@/components/task-dialog", () => ({ default: () => null }));

// ── helpers ──────────────────────────────────────────────────────────────────

function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    task_id: "task-1",
    status: "running",
    created_at: "2026-09-08T10:00:00Z",
    updated_at: "2026-09-08T10:05:00Z",
    ...overrides,
  };
}

function wrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={queryClient}>
        <TaskProvider>{children}</TaskProvider>
      </QueryClientProvider>
    );
  };
}

function seedTasks(queryClient: QueryClient, tasks: Task[]) {
  queryClient.setQueryData([...TASKS_QUERY_KEY], tasks);
}

// ── tests ─────────────────────────────────────────────────────────────────────

describe("TaskProvider — cancelTask", () => {
  beforeEach(() => {
    toast.success.mockClear();
    toast.error.mockClear();
    toast.info.mockClear();
  });

  it("transitions the task to 'cancelled' and emits a success toast", async () => {
    const qc = createTestQueryClient();
    const task = makeTask({
      files: { "file.pdf": { status: "running", error: "" } },
    });
    seedTasks(qc, [task]);

    // The GET handler must return the task so the invalidateQueries refetch
    // does not silently reset the cache to [].
    server.use(
      http.get("/api/tasks/enhanced", () =>
        HttpResponse.json({ tasks: [{ ...task, status: "cancelled" }] }),
      ),
      http.post("/api/tasks/task-1/cancel", () =>
        HttpResponse.json({ status: "cancelled", task_id: "task-1" }),
      ),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await act(async () => {
      await result.current.cancelTask("task-1");
    });

    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(
        "Task cancelled",
        expect.objectContaining({
          description: "Task has been cancelled successfully",
        }),
      ),
    );
  });

  it("marks in-progress file entries as failed when the task is cancelled", async () => {
    const qc = createTestQueryClient();
    const task = makeTask({
      files: {
        "running.pdf": { status: "running", error: "" },
        "already-done.pdf": { status: "completed", error: "" },
      },
    });
    seedTasks(qc, [task]);

    // Capture the updater function that task-context passes to setQueryData so we
    // can evaluate the cache transformation in isolation, without a refetch race.
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    let capturedUpdater: ((old: Task[] | undefined) => Task[]) | undefined;
    const origSetQueryData = qc.setQueryData.bind(qc);
    vi.spyOn(qc, "setQueryData").mockImplementation((key, updater, options) => {
      if (typeof updater === "function") {
        capturedUpdater = updater as (old: Task[] | undefined) => Task[];
      }
      return origSetQueryData(key, updater, options);
    });

    server.use(
      http.get("/api/tasks/enhanced", () => HttpResponse.json({ tasks: [] })),
      http.post("/api/tasks/task-1/cancel", () =>
        HttpResponse.json({ status: "cancelled", task_id: "task-1" }),
      ),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await act(async () => {
      await result.current.cancelTask("task-1");
    });

    await waitFor(() => expect(toast.success).toHaveBeenCalled());
    expect(capturedUpdater).toBeDefined();

    // Apply the updater to the original task list to verify its transformation.
    const updated = capturedUpdater?.([task])?.find(
      (t) => t.task_id === "task-1",
    );
    expect(updated?.status).toBe("cancelled");
    expect(updated?.files?.["running.pdf"]?.status).toBe("failed");
    expect(updated?.files?.["running.pdf"]?.error).toBe(
      "Task cancelled by user",
    );
    expect(updated?.files?.["already-done.pdf"]?.status).toBe("completed");
  });

  it("shows an error toast when the cancel API fails", async () => {
    const qc = createTestQueryClient();
    seedTasks(qc, [makeTask()]);

    server.use(
      http.post("/api/tasks/task-1/cancel", () =>
        HttpResponse.json({ error: "Cannot cancel" }, { status: 500 }),
      ),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await act(async () => {
      try {
        await result.current.cancelTask("task-1");
      } catch {
        // expected
      }
    });

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Failed to cancel task",
        expect.objectContaining({ description: "Cannot cancel" }),
      ),
    );
  });
});

describe("TaskProvider — cancelFile", () => {
  beforeEach(() => {
    toast.success.mockClear();
    toast.error.mockClear();
    toast.info.mockClear();
  });

  it("marks the specified file as failed in the cache and emits a success toast", async () => {
    const qc = createTestQueryClient();
    const task = makeTask({
      files: {
        "target.pdf": { status: "running", error: "" },
        "other.pdf": { status: "running", error: "" },
      },
    });

    // Capture the updater so we can verify the transformation without a refetch race.
    // eslint-disable-next-line @typescript-eslint/no-explicit-any
    let capturedUpdater: ((old: Task[] | undefined) => Task[]) | undefined;
    const origSetQueryData = qc.setQueryData.bind(qc);
    vi.spyOn(qc, "setQueryData").mockImplementation((key, updater, options) => {
      if (typeof updater === "function") {
        capturedUpdater = updater as (old: Task[] | undefined) => Task[];
      }
      return origSetQueryData(key, updater, options);
    });

    seedTasks(qc, [task]);

    server.use(
      http.get("/api/tasks/enhanced", () => HttpResponse.json({ tasks: [] })),
      http.post("/api/tasks/task-1/files/cancel", () =>
        HttpResponse.json({
          status: "cancelled",
          task_id: "task-1",
          file_path: "target.pdf",
        }),
      ),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await act(async () => {
      await result.current.cancelFile("task-1", "target.pdf");
    });

    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(
        "File cancelled",
        expect.objectContaining({
          description: "File has been cancelled successfully",
        }),
      ),
    );

    expect(capturedUpdater).toBeDefined();
    const updated = capturedUpdater?.([task])?.find(
      (t) => t.task_id === "task-1",
    );
    expect(updated?.files?.["target.pdf"]?.status).toBe("failed");
    expect(updated?.files?.["target.pdf"]?.error).toBe(
      "File cancelled by user",
    );
    expect(updated?.files?.["other.pdf"]?.status).toBe("running");
  });

  it("shows an info toast when the file is already completed (404-style error)", async () => {
    const qc = createTestQueryClient();
    seedTasks(qc, [makeTask()]);

    server.use(
      http.post("/api/tasks/task-1/files/cancel", () =>
        HttpResponse.json(
          { error: "File not found or cannot be cancelled" },
          { status: 404 },
        ),
      ),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await act(async () => {
      try {
        await result.current.cancelFile("task-1", "done.pdf");
      } catch {
        // expected — mutation throws on error
      }
    });

    await waitFor(() =>
      expect(toast.info).toHaveBeenCalledWith(
        "File already completed",
        expect.any(Object),
      ),
    );
  });

  it("shows an error toast for unexpected cancelFile failures", async () => {
    const qc = createTestQueryClient();
    seedTasks(qc, [makeTask()]);

    server.use(
      http.post("/api/tasks/task-1/files/cancel", () =>
        HttpResponse.json({ error: "Internal server error" }, { status: 500 }),
      ),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await act(async () => {
      try {
        await result.current.cancelFile("task-1", "file.pdf");
      } catch {
        // expected
      }
    });

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Failed to cancel file",
        expect.any(Object),
      ),
    );
  });
});

describe("TaskProvider — task completion with cancellations", () => {
  beforeEach(() => {
    toast.success.mockClear();
    toast.error.mockClear();
    toast.info.mockClear();
  });

  it("emits a 'File ingestion cancelled' info toast when all failures are cancellations", async () => {
    const qc = createTestQueryClient();

    // First request returns task as running (no previous tasks known).
    // Second request (after polling) returns it as completed with cancelled files.
    let callCount = 0;
    const runningTask: Task = makeTask({
      status: "running",
      files: { "file.pdf": { status: "running", error: "" } },
    });
    const completedTask: Task = {
      ...runningTask,
      status: "completed",
      successful_files: 0,
      failed_files: 1,
      files: {
        "file.pdf": { status: "failed", error: "Task cancelled by user" },
      },
    };

    server.use(
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        return HttpResponse.json({
          tasks: [callCount === 1 ? runningTask : completedTask],
        });
      }),
    );

    renderHook(() => useTask(), { wrapper: wrapper(qc) });

    // Wait for the running task to be loaded first, then the completed one.
    await waitFor(() => expect(callCount).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });

    await waitFor(
      () =>
        expect(toast.info).toHaveBeenCalledWith(
          "File ingestion cancelled",
          expect.any(Object),
        ),
      { timeout: 5000 },
    );
  });

  it("maps 'failed' file status to 'cancelled' when the parent task transitions to cancelled", async () => {
    const qc = createTestQueryClient();

    // Task must transition running → cancelled for the useEffect to process files.
    let callCount = 0;
    const runningTask: Task = makeTask({
      task_id: "task-2",
      status: "running",
      files: { "file.pdf": { status: "running", error: "" } },
    });
    const cancelledTask: Task = {
      ...runningTask,
      status: "cancelled",
      files: {
        "file.pdf": { status: "failed", error: "Task cancelled by user" },
      },
    };

    server.use(
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        return HttpResponse.json({
          tasks: [callCount === 1 ? runningTask : cancelledTask],
        });
      }),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    // Wait for the running task to be seen, then the cancelled one.
    await waitFor(() => expect(callCount).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });

    // After the transition, the file overlay should have status "cancelled".
    await waitFor(
      () => {
        const f = result.current.files.find((f) => f.task_id === "task-2");
        expect(f?.status).toBe("cancelled");
      },
      { timeout: 5000 },
    );
  });
});

describe("TaskProvider — skipped files (duplicate detection)", () => {
  beforeEach(() => {
    toast.success.mockClear();
    toast.error.mockClear();
    toast.info.mockClear();
    toast.warning.mockClear();
  });

  it("maps 'skipped' file status from result and stores the warning message", async () => {
    const qc = createTestQueryClient();

    let callCount = 0;
    const runningTask: Task = makeTask({
      task_id: "task-3",
      status: "running",
      files: { "duplicate.pdf": { status: "running", error: "" } },
    });
    const completedTask: Task = {
      ...runningTask,
      status: "completed",
      successful_files: 0,
      failed_files: 0,
      files: {
        "duplicate.pdf": {
          status: "skipped",
          error: "",
          result: {
            reason: "duplicate_content",
            warning:
              "Duplicate content — already exists in the knowledge base.",
          },
        },
      },
    };

    server.use(
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        return HttpResponse.json({
          tasks: [callCount === 1 ? runningTask : completedTask],
        });
      }),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    // Wait for the running task to be seen, then the completed one.
    await waitFor(() => expect(callCount).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });

    // The file overlay should have status "skipped", skip_reason and warning set.
    await waitFor(
      () => {
        const f = result.current.files.find((f) => f.task_id === "task-3");
        expect(f?.status).toBe("skipped");
        expect(f?.skip_reason).toBe("duplicate_content");
        expect(f?.warning).toBe(
          "Duplicate content — already exists in the knowledge base.",
        );
      },
      { timeout: 5000 },
    );
  });

  it("emits a 'Duplicate file skipped' warning toast when all files are skipped", async () => {
    const qc = createTestQueryClient();

    let callCount = 0;
    const runningTask: Task = makeTask({
      task_id: "task-4",
      status: "running",
      files: { "dup.pdf": { status: "running", error: "" } },
    });
    const completedTask: Task = {
      ...runningTask,
      status: "completed",
      successful_files: 0,
      failed_files: 0,
      files: {
        "dup.pdf": {
          status: "skipped",
          error: "",
          result: { reason: "duplicate_content", warning: "Duplicate content" },
        },
      },
    };

    server.use(
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        return HttpResponse.json({
          tasks: [callCount === 1 ? runningTask : completedTask],
        });
      }),
    );

    renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await waitFor(() => expect(callCount).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });

    await waitFor(
      () =>
        expect(toast.warning).toHaveBeenCalledWith(
          "Duplicate file skipped",
          expect.objectContaining({
            description:
              "1 file skipped — duplicate content already in knowledge base",
          }),
        ),
      { timeout: 5000 },
    );
  });

  it("emits a success toast with skip count when some files succeed and some are skipped", async () => {
    const qc = createTestQueryClient();

    let callCount = 0;
    const runningTask: Task = makeTask({
      task_id: "task-5",
      status: "running",
      files: {
        "new.pdf": { status: "running", error: "" },
        "dup.pdf": { status: "running", error: "" },
      },
    });
    const completedTask: Task = {
      ...runningTask,
      status: "completed",
      // Backend counts skipped files in successful_files, so 1 real + 1 skipped = 2
      successful_files: 2,
      failed_files: 0,
      files: {
        "new.pdf": { status: "completed", error: "" },
        "dup.pdf": {
          status: "skipped",
          error: "",
          result: { reason: "duplicate_content", warning: "Duplicate" },
        },
      },
    };

    server.use(
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        return HttpResponse.json({
          tasks: [callCount === 1 ? runningTask : completedTask],
        });
      }),
    );

    renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await waitFor(() => expect(callCount).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });

    await waitFor(
      () =>
        expect(toast.success).toHaveBeenCalledWith(
          "Task completed",
          expect.objectContaining({
            description:
              "1 file uploaded successfully, 1 file skipped (duplicate content)",
          }),
        ),
      { timeout: 5000 },
    );
  });

  const refusedOverwriteCases: Array<{
    name: string;
    files: NonNullable<Task["files"]>;
    successful_files: number;
    failed_files?: number;
    title: string;
    description: string;
  }> = [
    {
      name: "every file was refused",
      files: {
        "theirs.pdf": {
          status: "skipped",
          error: "",
          result: {
            reason: "duplicate_not_replaceable",
            warning:
              "A document with this name already exists and could not be replaced. You may not have permission to replace it.",
          },
        },
      },
      successful_files: 1,
      title: "Existing document not replaced",
      description:
        "1 file not replaced — you may not have permission to replace the existing document",
    },
    {
      name: "some files uploaded, some refused, some duplicate content",
      files: {
        "new.pdf": { status: "completed", error: "" },
        "same.pdf": {
          status: "skipped",
          error: "",
          result: { reason: "duplicate_content", warning: "Duplicate" },
        },
        "a.pdf": {
          status: "skipped",
          error: "",
          result: { reason: "duplicate_not_replaceable" },
        },
        "b.pdf": {
          status: "skipped",
          error: "",
          result: { reason: "duplicate_not_replaceable" },
        },
      },
      // Backend counts every skip in successful_files: 1 real + 3 skipped.
      successful_files: 4,
      title: "Existing documents not replaced",
      description:
        "1 file uploaded successfully, 1 file skipped (duplicate content), 2 files not replaced — you may not have permission to replace the existing documents",
    },
    {
      // r4938157142: the failure branch used to drop the refusal and fall
      // through to "Task completed".
      name: "one file uploaded, one refused, one failed",
      files: {
        "new.pdf": { status: "completed", error: "" },
        "theirs.pdf": {
          status: "skipped",
          error: "",
          result: { reason: "duplicate_not_replaceable" },
        },
        "broken.pdf": { status: "failed", error: "Docling conversion failed" },
      },
      // 1 real + 1 skipped.
      successful_files: 2,
      failed_files: 1,
      title: "Existing document not replaced",
      description:
        "1 file uploaded successfully, 1 file failed, 1 file not replaced — you may not have permission to replace the existing document",
    },
    {
      // The refusal outranks the "cancelled" info toast.
      name: "one file refused, one cancelled",
      files: {
        "theirs.pdf": {
          status: "skipped",
          error: "",
          result: { reason: "duplicate_not_replaceable" },
        },
        "stopped.pdf": {
          status: "failed",
          error: "File cancelled by user",
          failure_phase: "cancelled",
        },
      },
      successful_files: 1,
      failed_files: 1,
      title: "Existing document not replaced",
      description:
        "1 file cancelled, 1 file not replaced — you may not have permission to replace the existing document",
    },
  ];

  it.each(
    refusedOverwriteCases,
  )("emits a warning toast, not 'Task completed', when $name", async ({
    files,
    successful_files,
    failed_files = 0,
    title,
    description,
  }) => {
    // gh-123552: an overwrite the user explicitly asked for was refused, so
    // the existing document is unchanged. A green "Task completed — 0 files
    // uploaded successfully" hid that.
    const qc = createTestQueryClient();

    let callCount = 0;
    const runningTask: Task = makeTask({
      task_id: "task-nr",
      status: "running",
      files: Object.fromEntries(
        Object.keys(files).map((name) => [
          name,
          { status: "running", error: "" },
        ]),
      ),
    });
    const completedTask: Task = {
      ...runningTask,
      status: "completed",
      successful_files,
      failed_files,
      files,
    };

    server.use(
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        return HttpResponse.json({
          tasks: [callCount === 1 ? runningTask : completedTask],
        });
      }),
    );

    renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await waitFor(
      () =>
        expect(toast.warning).toHaveBeenCalledWith(
          title,
          expect.objectContaining({ description }),
        ),
      { timeout: 5000 },
    );
    expect(toast.success).not.toHaveBeenCalled();
    expect(toast.info).not.toHaveBeenCalled();
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("keeps skipped file overlays in the table after task completion", async () => {
    const qc = createTestQueryClient();

    let callCount = 0;
    const runningTask: Task = makeTask({
      task_id: "task-6",
      status: "running",
      files: { "skipped.pdf": { status: "running", error: "" } },
    });
    const completedTask: Task = {
      ...runningTask,
      status: "completed",
      successful_files: 0,
      failed_files: 0,
      files: {
        "skipped.pdf": {
          status: "skipped",
          error: "",
          result: { warning: "Duplicate" },
        },
      },
    };

    server.use(
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        return HttpResponse.json({
          tasks: [callCount === 1 ? runningTask : completedTask],
        });
      }),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await waitFor(() => expect(callCount).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });

    // Skipped files should remain in the overlay (not be removed).
    await waitFor(
      () => {
        const f = result.current.files.find((f) => f.task_id === "task-6");
        expect(f?.status).toBe("skipped");
        expect(f).toBeDefined();
      },
      { timeout: 5000 },
    );
  });

  it("treats 1 failed + 1 skipped + 0 successful as total failure", async () => {
    const qc = createTestQueryClient();

    let callCount = 0;
    const runningTask: Task = makeTask({
      task_id: "task-7",
      status: "running",
      files: {
        "fail.pdf": { status: "running", error: "" },
        "dup.pdf": { status: "running", error: "" },
      },
    });
    const completedTask: Task = {
      ...runningTask,
      status: "completed",
      successful_files: 0,
      failed_files: 1,
      files: {
        "fail.pdf": { status: "failed", error: "Error" },
        "dup.pdf": {
          status: "skipped",
          error: "",
          result: { warning: "Duplicate" },
        },
      },
    };

    server.use(
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        return HttpResponse.json({
          tasks: [callCount === 1 ? runningTask : completedTask],
        });
      }),
    );

    renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await waitFor(() => expect(callCount).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });

    // failedFiles > 0 and successfulFiles === 0 → total failure, even with skipped files.
    await waitFor(
      () => {
        expect(toast.error).toHaveBeenCalled();
        expect(toast.success).not.toHaveBeenCalled();
      },
      { timeout: 5000 },
    );
  });
});

describe("TaskProvider — source-deleted overlays", () => {
  it("does not create a knowledge overlay for a source-deleted file", async () => {
    const qc = createTestQueryClient();
    const task = makeTask({
      status: "running",
      files: {
        "file-id-1": {
          status: "completed",
          filename: "gone.pdf",
          result: { reason: "deleted_at_source" },
        },
      },
    });
    server.use(
      http.get("/api/tasks/enhanced", () =>
        HttpResponse.json({ tasks: [task] }),
      ),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await waitFor(() => expect(result.current.tasks).toHaveLength(1));
    expect(
      result.current.files.some((file) => file.source_url === "file-id-1"),
    ).toBe(false);
  });

  it("drops a processing overlay when the file is later deleted at the source", async () => {
    const qc = createTestQueryClient();
    let callCount = 0;
    const runningTask = makeTask({
      status: "running",
      files: {
        "file-id-1": { status: "running", filename: "gone.pdf" },
      },
    });
    const deletedTask = makeTask({
      status: "running",
      files: {
        "file-id-1": {
          status: "completed",
          filename: "gone.pdf",
          result: { reason: "deleted_at_source" },
        },
      },
    });

    server.use(
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        return HttpResponse.json({
          tasks: [callCount === 1 ? runningTask : deletedTask],
        });
      }),
    );

    const { result } = renderHook(() => useTask(), { wrapper: wrapper(qc) });

    await waitFor(() =>
      expect(
        result.current.files.some((file) => file.source_url === "file-id-1"),
      ).toBe(true),
    );

    await waitFor(() => expect(callCount).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });

    await waitFor(
      () =>
        expect(
          result.current.files.some((file) => file.source_url === "file-id-1"),
        ).toBe(false),
      { timeout: 5000 },
    );
  });
});

describe("TaskProvider — failed documents refresh", () => {
  function TaskConsumer() {
    useTask();
    return null;
  }

  function serveRunningThenCompleted(finalStatus: Task["status"]) {
    let callCount = 0;
    const runningTask: Task = makeTask({
      status: "running",
      files: { "file.pdf": { status: "running", error: "" } },
    });
    const finalTask: Task = {
      ...runningTask,
      status: finalStatus,
      successful_files: 0,
      failed_files: 1,
      files: { "file.pdf": { status: "failed", error: "corrupt file" } },
    };
    const handlers = [
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        return HttpResponse.json({
          tasks: [callCount === 1 ? runningTask : finalTask],
        });
      }),
    ];
    return { handlers, calls: () => callCount };
  }

  it("invalidates the failed-ingestions query when a task completes", async () => {
    const qc = createTestQueryClient();
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    const { handlers, calls } = serveRunningThenCompleted("completed");

    renderWithProviders(<TaskConsumer />, {
      queryClient: qc,
      providers: ["task"],
      handlers,
    });

    await waitFor(() => expect(calls()).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });
    await waitFor(
      () =>
        expect(invalidate).toHaveBeenCalledWith({
          queryKey: ["failed-ingestions"],
        }),
      { timeout: 5000 },
    );
  });

  it("does not invalidate it while the task is still running", async () => {
    const qc = createTestQueryClient();
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    const { handlers, calls } = serveRunningThenCompleted("running");

    renderWithProviders(<TaskConsumer />, {
      queryClient: qc,
      providers: ["task"],
      handlers,
    });

    await waitFor(() => expect(calls()).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });
    expect(invalidate).not.toHaveBeenCalledWith({
      queryKey: ["failed-ingestions"],
    });
  });

  function serveSecondTaskAlreadyTerminal(historical: boolean) {
    let callCount = 0;
    const other: Task = makeTask({ task_id: "other", status: "running" });
    const quick: Task = makeTask({
      task_id: "quick",
      status: "completed",
      successful_files: 0,
      failed_files: 1,
      files: { "file.pdf": { status: "failed", error: "corrupt file" } },
    });
    const handlers = [
      http.get("/api/tasks/enhanced", () => {
        callCount++;
        // Poll 1 loads `other` (and `quick` too when it is historical); poll 2
        // shows `quick` for the first time when it is not.
        const first = historical ? [other, quick] : [other];
        return HttpResponse.json({
          tasks: callCount === 1 ? first : [other, quick],
        });
      }),
    ];
    return { handlers, calls: () => callCount };
  }

  it("invalidates it for a task first seen already terminal", async () => {
    const qc = createTestQueryClient();
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    const { handlers, calls } = serveSecondTaskAlreadyTerminal(false);

    renderWithProviders(<TaskConsumer />, {
      queryClient: qc,
      providers: ["task"],
      handlers,
    });

    await waitFor(() => expect(calls()).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });
    await waitFor(
      () =>
        expect(invalidate).toHaveBeenCalledWith({
          queryKey: ["failed-ingestions"],
        }),
      { timeout: 5000 },
    );
  });

  it("does not invalidate it for terminal tasks loaded at initialization", async () => {
    const qc = createTestQueryClient();
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    const { handlers, calls } = serveSecondTaskAlreadyTerminal(true);

    renderWithProviders(<TaskConsumer />, {
      queryClient: qc,
      providers: ["task"],
      handlers,
    });

    await waitFor(() => expect(calls()).toBeGreaterThanOrEqual(2), {
      timeout: 5000,
    });
    expect(invalidate).not.toHaveBeenCalledWith({
      queryKey: ["failed-ingestions"],
    });
  });
});

describe("TaskProvider — failed documents button after a fast ingestion", () => {
  const OLD_TERMINAL: Task = makeTask({
    task_id: "old",
    status: "completed",
    successful_files: 1,
    failed_files: 0,
  });
  const QUICK_FAILED: Task = makeTask({
    task_id: "quick",
    status: "completed",
    successful_files: 0,
    failed_files: 1,
    files: { "file.pdf": { status: "failed", error: "corrupt file" } },
  });

  /** Mirrors how the search bar shows the "Failed documents" button. */
  function Harness() {
    const { addTask } = useTask();
    const { data } = useFailedIngestionsQuery();
    const count = data?.failures.length ?? 0;
    return (
      <>
        <button type="button" onClick={() => addTask("quick")}>
          add task
        </button>
        {count > 0 ? (
          <button type="button">Failed documents ({count})</button>
        ) : null}
      </>
    );
  }

  /**
   * The server's task list is swapped by the test. A failure only exists once
   * the tasks endpoint has served the terminal task, like the real backend
   * records it as the file fails.
   */
  function serveStack(initialTasks: Task[]) {
    const state = { tasks: initialTasks, failureRecorded: false };
    server.use(
      http.get("/api/tasks/enhanced", () => {
        if (state.tasks.some((task) => task.task_id === "quick")) {
          state.failureRecorded = true;
        }
        return HttpResponse.json({ tasks: state.tasks });
      }),
      http.get("/api/connectors/failed-ingestions", () =>
        HttpResponse.json({
          max_attempts: 3,
          failures: state.failureRecorded
            ? [
                {
                  connector_type: "aws_s3",
                  file_id: "bucket::file.pdf",
                  filename: "file.pdf",
                  last_error: "corrupt file",
                  attempt_count: 1,
                  skipped: false,
                  first_failed_at: "2026-09-08T10:00:00+00:00",
                  last_failed_at: "2026-09-08T10:00:00+00:00",
                },
              ]
            : [],
        }),
      ),
    );
    return state;
  }

  it("shows the button when the first fetch was empty and a task finishes before the delayed refetch", async () => {
    const state = serveStack([]);
    const qc = createTestQueryClient();
    renderWithProviders(<Harness />, { queryClient: qc, providers: ["task"] });

    await waitFor(() =>
      expect(qc.getQueryState(["failed-ingestions"])?.status).toBe("success"),
    );
    expect(screen.queryByText(/Failed documents/)).toBeNull();

    state.tasks = [QUICK_FAILED];
    await userEvent.click(screen.getByText("add task"));

    expect(
      await screen.findByText("Failed documents (1)", {}, { timeout: 5000 }),
    ).toBeTruthy();
  });

  it("shows the button when the history was cleared before the task finished", async () => {
    const state = serveStack([OLD_TERMINAL]);
    const qc = createTestQueryClient();
    renderWithProviders(<Harness />, { queryClient: qc, providers: ["task"] });

    await waitFor(() =>
      expect(qc.getQueryState(["failed-ingestions"])?.status).toBe("success"),
    );
    await waitFor(() =>
      expect(qc.getQueryData([...TASKS_QUERY_KEY])).toEqual([OLD_TERMINAL]),
    );

    // The user clears their task history.
    act(() => {
      qc.setQueryData<Task[]>([...TASKS_QUERY_KEY], []);
    });
    expect(screen.queryByText(/Failed documents/)).toBeNull();

    state.tasks = [QUICK_FAILED];
    await userEvent.click(screen.getByText("add task"));

    expect(
      await screen.findByText("Failed documents (1)", {}, { timeout: 5000 }),
    ).toBeTruthy();
  });

  it("still treats terminal tasks in the first fetch as history", async () => {
    serveStack([OLD_TERMINAL]);
    const qc = createTestQueryClient();
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    renderWithProviders(<Harness />, { queryClient: qc, providers: ["task"] });

    await waitFor(() =>
      expect(qc.getQueryData([...TASKS_QUERY_KEY])).toEqual([OLD_TERMINAL]),
    );
    // Let the effect that handles the first fetch run.
    await act(async () => {});

    expect(invalidate).not.toHaveBeenCalledWith({
      queryKey: ["failed-ingestions"],
    });
  });
});
