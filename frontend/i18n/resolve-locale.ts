import { DEFAULT_LOCALE, isLocale, type Locale } from "./locales";

/** Highest-q enabled match on the primary subtag; ties keep header order. */
function fromAcceptLanguage(
  header: string,
  enabled: readonly Locale[],
): Locale | undefined {
  let best: { locale: Locale; q: number } | undefined;
  for (const part of header.split(",")) {
    const [tag, ...params] = part.trim().split(";");
    const primary = tag.trim().toLowerCase().split("-")[0];
    if (!isLocale(primary) || !enabled.includes(primary)) continue;
    let q = 1;
    for (const param of params) {
      const [key, value] = param.split("=");
      if (key.trim().toLowerCase() === "q") q = Number.parseFloat(value);
    }
    if (!(q > 0)) continue;
    if (!best || q > best.q) best = { locale: primary, q };
  }
  return best?.locale;
}

export function resolveLocale(input: {
  cookie?: string;
  acceptLanguage?: string | null;
  enabled: readonly Locale[];
}): Locale {
  const { cookie, acceptLanguage, enabled } = input;
  if (isLocale(cookie) && enabled.includes(cookie)) return cookie;
  if (acceptLanguage) {
    const match = fromAcceptLanguage(acceptLanguage, enabled);
    if (match) return match;
  }
  return DEFAULT_LOCALE;
}
