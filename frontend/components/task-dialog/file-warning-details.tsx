"use client";

import { AlertTriangle } from "lucide-react";
import { useIsCloudBrand } from "@/contexts/brand-context";
import { cn } from "@/lib/utils";

interface TaskDialogFileWarningDetailsProps {
  message: string;
}

/**
 * Why a skipped ("Warning") file was not ingested. A skip leaves the knowledge
 * base unchanged, and the toast that announces it is gone after a reload, so
 * the reason must stay readable here: an overwrite that was refused otherwise
 * reads as a successful update. Indented like `TaskDialogFileErrorDetails`.
 */
export function TaskDialogFileWarningDetails({
  message,
}: TaskDialogFileWarningDetailsProps) {
  const isCloudBrand = useIsCloudBrand();

  return (
    <div
      className={cn(
        isCloudBrand
          ? "pl-task-dialog-error-indent-cloud"
          : "pl-task-dialog-error-indent",
        "pr-4 pb-4",
        !isCloudBrand && "border-t border-muted/60 py-2 pr-3",
      )}
    >
      <div className="grid grid-cols-[--spacing(4)_minmax(0,1fr)] items-start gap-x-3">
        <AlertTriangle
          className="h-4 w-4 shrink-0 text-muted-foreground"
          aria-hidden
        />
        <p
          role="note"
          className="whitespace-pre-wrap wrap-break-word text-sm text-foreground/90"
        >
          {message}
        </p>
      </div>
    </div>
  );
}
