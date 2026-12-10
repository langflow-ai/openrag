export const LOCALES = ["en", "fr"] as const;
export type Locale = (typeof LOCALES)[number];
export const DEFAULT_LOCALE: Locale = "en";
export const LOCALE_COOKIE = "NEXT_LOCALE";

export function isLocale(v: unknown): v is Locale {
  return typeof v === "string" && (LOCALES as readonly string[]).includes(v);
}

/**
 * Parse the comma-separated OPENRAG_UI_LOCALES list. Entries are
 * case-insensitive and reduced to their primary subtag (`fr-FR` enables
 * `fr`). Unknown entries are dropped and the default locale is always
 * present and first.
 */
export function getEnabledLocales(
  raw: string | undefined = process.env.OPENRAG_UI_LOCALES,
): Locale[] {
  const requested = (raw ?? "")
    .split(",")
    .map((s) => s.trim().toLowerCase().split("-")[0])
    .filter(isLocale);
  return Array.from(new Set<Locale>([DEFAULT_LOCALE, ...requested]));
}
