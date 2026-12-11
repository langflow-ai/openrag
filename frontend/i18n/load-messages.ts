import en from "@/messages/en";
import { DEFAULT_LOCALE, type Locale } from "./locales";

export type Messages = typeof en;
export type Namespace = keyof Messages;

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

/** A locale's file for one namespace, or nothing if it has no such file yet. */
async function loadNamespace(locale: Locale, ns: Namespace): Promise<Tree> {
  try {
    return (await import(`@/messages/${locale}/${ns}.json`)).default;
  } catch {
    return {};
  }
}

/** Load a locale's messages, filling any missing keys from English. */
export async function loadMessages(locale: Locale): Promise<Messages> {
  if (locale === DEFAULT_LOCALE) return en;
  const namespaces = Object.keys(en) as Namespace[];
  const files = await Promise.all(
    namespaces.map((ns) => loadNamespace(locale, ns)),
  );
  const localized = Object.fromEntries(
    namespaces.map((ns, i) => [ns, files[i]]),
  );
  return deepMerge(en, localized) as Messages;
}
