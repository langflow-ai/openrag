import type { Formats } from "next-intl";

/**
 * Named formats for `useFormatter()`, so the same kind of value looks the same
 * everywhere: `format.dateTime(date, "date")`. Add a name here rather than
 * passing one-off options at a call site. Each locale orders the parts its own
 * way ("Dec 10, 2026" in English, "10 déc. 2026" in French).
 */
export const formats = {
  dateTime: {
    // Dec 10, 2026
    date: { year: "numeric", month: "short", day: "numeric" },
    // Dec 10, 2026, 3:04 PM
    dateTime: {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    },
    // 3:04 PM
    time: { hour: "numeric", minute: "2-digit" },
    // 3:04:27 PM, for log entries and refresh times where seconds matter
    timeWithSeconds: { hour: "numeric", minute: "2-digit", second: "2-digit" },
  },
} satisfies Formats;
