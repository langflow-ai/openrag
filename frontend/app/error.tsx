"use client";

import { useTranslations } from "next-intl";
import { useEffect } from "react";
import { isChunkLoadError } from "@/lib/utils";

export default function ErrorPage({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  const t = useTranslations("app.error");
  useEffect(() => {
    console.error("Application error:", error);
  }, [error]);

  if (isChunkLoadError(error)) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-background">
        <div className="flex flex-col items-center gap-4 text-center max-w-md px-4">
          <h2 className="text-xl font-semibold">{t("chunkLoadTitle")}</h2>
          <p className="text-muted-foreground">{t("chunkLoadDescription")}</p>
          {error.digest && (
            <p className="text-xs text-muted-foreground/60">
              {t("errorId", { digest: error.digest })}
            </p>
          )}
          <button
            type="button"
            onClick={() => window.location.reload()}
            className="px-4 py-2 bg-primary text-primary-foreground rounded-md hover:bg-primary/90"
          >
            {t("reload")}
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-background">
      <div className="flex flex-col items-center gap-4 text-center max-w-md px-4">
        <h2 className="text-xl font-semibold">{t("renderTitle")}</h2>
        <p className="text-muted-foreground">{t("renderDescription")}</p>
        {error.digest && (
          <p className="text-xs text-muted-foreground/60">
            {t("errorId", { digest: error.digest })}
          </p>
        )}
        <button
          type="button"
          onClick={() => reset()}
          className="px-4 py-2 bg-primary text-primary-foreground rounded-md hover:bg-primary/90"
        >
          {t("reset")}
        </button>
      </div>
    </div>
  );
}
