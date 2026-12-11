export const TIME_ZONE_COOKIE = "NEXT_TIMEZONE";

// Used until the browser has reported its zone, which is only the first
// request from a new browser.
export const DEFAULT_TIME_ZONE = "UTC";

/**
 * The cookie's zone if this runtime recognises it, otherwise UTC. A zone the
 * server can't format would make every date call throw.
 *
 * Returns the cookie as the browser wrote it, not the runtime's name for it:
 * Node calls Asia/Kolkata "Asia/Calcutta", and TimeZoneSync compares names
 * exactly, so a renamed zone would refresh the page on every load.
 */
export function resolveTimeZone(cookie: string | undefined): string {
  if (!cookie) return DEFAULT_TIME_ZONE;
  try {
    new Intl.DateTimeFormat("en", { timeZone: cookie });
    return cookie;
  } catch {
    return DEFAULT_TIME_ZONE;
  }
}
