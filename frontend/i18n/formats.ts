import type { Formats } from "next-intl";

/**
 * Named formats for `useFormatter()`, so the same kind of value looks the same
 * everywhere: `format.dateTime(date, "date")`. Add a name here rather than
 * passing one-off options at a call site. Each locale orders the parts its own
 * way ("Dec 10, 2026" in English, "10 déc. 2026" in French).
 */
export const formats = {
  list: { fields: { type: "conjunction", style: "long" } },
  number: {
    integer: { maximumFractionDigits: 0 },
    seconds: { minimumFractionDigits: 1, maximumFractionDigits: 1 },
    usd: { style: "currency", currency: "USD" },
    fractionalUsd: {
      style: "currency",
      currency: "USD",
      minimumFractionDigits: 3,
      maximumFractionDigits: 3,
    },
    context: { notation: "compact", maximumFractionDigits: 1 },
  },
  dateTime: {
    // Dec 10, 2026
    calendarDate: {
      year: "numeric",
      month: "short",
      day: "numeric",
      timeZone: "UTC",
    },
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
