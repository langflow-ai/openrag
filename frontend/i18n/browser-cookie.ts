// Cookies the browser writes for the server to read on the next request: the
// chosen locale and the browser's time zone. They are written here rather than
// by a server action, which a proxy that rewrites Host would reject.

// One year, in seconds.
const MAX_AGE = 60 * 60 * 24 * 365;

export function readBrowserCookie(name: string): string | undefined {
  const prefix = `${name}=`;
  return document.cookie
    .split("; ")
    .find((c) => c.startsWith(prefix))
    ?.slice(prefix.length);
}

/** Only for values that need no encoding, such as locales and IANA zones. */
export function writeBrowserCookie(name: string, value: string) {
  document.cookie = `${name}=${value}; path=/; max-age=${MAX_AGE}; samesite=lax`;
}
