import { useTranslations } from "next-intl";
import { useCallback } from "react";
import { parseStatusDate } from "@/lib/status-utils";

/**
 * Returns a function that turns a timestamp into "just now", "45s ago",
 * "5m ago", "2h ago" or "3d ago". Accepts ISO-8601 strings, Unix epoch
 * integers or Unix float seconds. Gives "—" for no value and "Unknown time"
 * for one it cannot parse.
 *
 * A hook rather than a plain function because it shows translated text.
 */
export function useFormatRelative(): (value?: string | null) => string {
  const t = useTranslations("app.relativeTime");
  return useCallback(
    (value?: string | null) => {
      if (!value) return t("none");
      const date = parseStatusDate(value);
      if (Number.isNaN(date.getTime())) return t("unknown");

      const diffMs = Date.now() - date.getTime();
      const secs = Math.round(diffMs / 1000);
      if (secs < 45) return t("justNow");

      const mins = Math.floor(diffMs / 60_000);
      // 45–59s would otherwise be "0m ago".
      if (mins < 1) return t("secondsAgo", { count: secs });
      if (mins < 60) return t("minutesAgo", { count: mins });
      const hrs = Math.floor(diffMs / 3_600_000);
      if (hrs < 24) return t("hoursAgo", { count: hrs });
      return t("daysAgo", { count: Math.floor(diffMs / 86_400_000) });
    },
    [t],
  );
}
