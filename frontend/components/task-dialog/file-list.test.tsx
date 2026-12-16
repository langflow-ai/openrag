import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import type { TaskFileEntry } from "@/app/api/queries/useGetTasksQuery";
import type { Task } from "@/contexts/task-context";
import { render, screen, userEvent } from "@/test-utils/render";
import { TaskDialogFileList } from "./file-list";

// TaskDialogFileList is props-only; the parent owns which row is expanded, so
// a small stateful harness stands in for useTaskDialog. BrandContext has a
// default value, so plain `render` exercises the default (OSS) brand path.

const NOT_REPLACED =
  "A document with this name already exists and could not be replaced. " +
  "You may not have permission to replace it.";

function Harness({ files }: { files: Record<string, TaskFileEntry> }) {
  const [expandedPath, setExpandedPath] = useState<string | null>(null);
  const entries = Object.entries(files);
  const task: Task = {
    task_id: "task-1",
    status: "completed",
    created_at: "2026-12-15T00:00:00Z",
    updated_at: "2026-12-15T00:00:00Z",
    files,
  };

  return (
    <TaskDialogFileList
      task={task}
      entries={entries}
      retryIngestionEntries={[]}
      totalSourceCount={entries.length}
      nameSort="asc"
      onToggleNameSort={vi.fn()}
      expandedPath={expandedPath}
      onExpandedPathChange={setExpandedPath}
      selectablePaths={[]}
      selectedPaths={new Set()}
      allSelectableSelected={false}
      onToggleSelectedPath={vi.fn()}
      onToggleSelectAllVisible={vi.fn()}
      allRetryIngestionsSelected={false}
      onToggleSelectAllRetryIngestions={vi.fn()}
      selectedCount={0}
      retryIngestionSelectedCount={0}
      onCancelFile={vi.fn()}
    />
  );
}

describe("TaskDialogFileList — skipped file reasons", () => {
  it("expands a skipped file to show why it was not replaced", async () => {
    const user = userEvent.setup();
    render(
      <Harness
        files={{
          "report.pdf": {
            status: "skipped",
            filename: "report.pdf",
            result: {
              reason: "duplicate_not_replaceable",
              warning: NOT_REPLACED,
            },
          },
        }}
      />,
    );

    expect(await screen.findByText("Warning")).toBeInTheDocument();
    // Collapsed until asked for, like a failed row's details.
    expect(screen.queryByText(NOT_REPLACED)).not.toBeInTheDocument();

    const expand = screen.getByRole("button", { name: "Expand warning" });
    expect(expand).toHaveAttribute("aria-expanded", "false");
    await user.click(expand);

    expect(await screen.findByRole("note")).toHaveTextContent(NOT_REPLACED);
    expect(
      screen.getByRole("button", { name: "Collapse warning" }),
    ).toHaveAttribute("aria-expanded", "true");

    await user.click(screen.getByRole("button", { name: "Collapse warning" }));
    expect(screen.queryByText(NOT_REPLACED)).not.toBeInTheDocument();
  });

  it("expands the row from its file name as well", async () => {
    const user = userEvent.setup();
    render(
      <Harness
        files={{
          "report.pdf": {
            status: "skipped",
            filename: "report.pdf",
            result: {
              reason: "duplicate_filename",
              warning: "Already exists.",
            },
          },
        }}
      />,
    );

    await user.click(await screen.findByRole("button", { name: "report.pdf" }));

    expect(await screen.findByRole("note")).toHaveTextContent(
      "Already exists.",
    );
  });

  it("leaves a skipped file without a reason, and a completed file, unexpandable", async () => {
    render(
      <Harness
        files={{
          "bare.pdf": { status: "skipped", filename: "bare.pdf" },
          "done.pdf": {
            status: "completed",
            filename: "done.pdf",
            result: { warning: "ignored on a completed file" },
          },
        }}
      />,
    );

    expect(
      await screen.findByRole("button", { name: "bare.pdf" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "done.pdf" })).toBeDisabled();
    expect(
      screen.queryByRole("button", { name: /^Expand (warning|error)$/ }),
    ).not.toBeInTheDocument();
  });

  it("keeps the error expander on failed rows", async () => {
    render(
      <Harness
        files={{
          "broken.pdf": {
            status: "failed",
            filename: "broken.pdf",
            error: "Docling conversion failed",
            result: { warning: "not shown for a failure" },
          },
        }}
      />,
    );

    expect(
      await screen.findByRole("button", { name: "Expand error" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Expand warning" }),
    ).not.toBeInTheDocument();
  });
});
