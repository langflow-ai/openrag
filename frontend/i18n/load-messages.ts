import en from "@/messages/en.json";
import { DEFAULT_LOCALE, type Locale } from "./locales";

export type Messages = typeof import("@/messages/en.json");

type Tree = { [key: string]: unknown };

function isTree(v: unknown): v is Tree {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function deepMerge(base: Tree, override: Tree): Tree {
  const out: Tree = { ...base };
  for (const [key, value] of Object.entries(override)) {
    const current = out[key];
    out[key] =
      isTree(current) && isTree(value) ? deepMerge(current, value) : value;
  }
  return out;
}

/** Load a locale's messages, filling any missing keys from English. */
export async function loadMessages(locale: Locale): Promise<Messages> {
  if (locale === DEFAULT_LOCALE) return en;
  const localized = (await import(`@/messages/${locale}.json`)).default;
  return deepMerge(en, localized) as Messages;
}
