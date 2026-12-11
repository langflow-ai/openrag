#!/usr/bin/env node
/**
 * Translation key report.
 *
 * Compares the English messages in messages/en/ (the source of truth) with
 * every other messages/<locale>/ directory, one <namespace>.json at a time.
 *   - Keys missing from a locale: `::warning` only. Locales may be incomplete
 *     while a translation is in progress.
 *   - Keys present in a locale but not in English: `::error`, exit 1. These are
 *     orphans or typos.
 *
 * Usage: node scripts/check-i18n-keys.mjs
 */
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

/** Dot-joined paths of every leaf, sorted. Empty objects yield none. */
export function leafPaths(obj, prefix = "") {
  const out = [];
  for (const [key, value] of Object.entries(obj)) {
    const p = prefix ? `${prefix}.${key}` : key;
    if (value !== null && typeof value === "object") {
      out.push(...leafPaths(value, p));
    } else {
      out.push(p);
    }
  }
  return out.sort();
}

export function diffKeys(base, other) {
  const baseKeys = new Set(leafPaths(base));
  const otherKeys = new Set(leafPaths(other));
  return {
    missing: [...baseKeys].filter((k) => !otherKeys.has(k)).sort(),
    extra: [...otherKeys].filter((k) => !baseKeys.has(k)).sort(),
  };
}

/** `{ namespace: messages }` for every `<namespace>.json` in a locale's dir. */
export function readLocale(localeDir) {
  const out = {};
  for (const file of readdirSync(localeDir).sort()) {
    if (!file.endsWith(".json")) continue;
    out[path.basename(file, ".json")] = JSON.parse(
      readFileSync(path.join(localeDir, file), "utf8"),
    );
  }
  return out;
}

/** Returns the annotation lines to print and the process exit code. */
export function runCheck(messagesDir) {
  const base = readLocale(path.join(messagesDir, "en"));
  const lines = [];
  let exitCode = 0;
  const others = readdirSync(messagesDir, { withFileTypes: true })
    .filter((d) => d.isDirectory() && d.name !== "en")
    .map((d) => d.name)
    .sort();
  for (const locale of others) {
    const localized = readLocale(path.join(messagesDir, locale));
    const namespaces = [
      ...new Set([...Object.keys(base), ...Object.keys(localized)]),
    ].sort();
    for (const ns of namespaces) {
      const { missing, extra } = diffKeys(base[ns] ?? {}, localized[ns] ?? {});
      const rel = `frontend/messages/${locale}/${ns}.json`;
      if (missing.length > 0) {
        lines.push(
          `::warning file=${rel}::${locale} is missing ${missing.length} ${missing.length === 1 ? "key" : "keys"} in ${ns}`,
          ...missing.map((k) => `  missing: ${ns}.${k}`),
        );
      }
      if (extra.length > 0) {
        exitCode = 1;
        lines.push(
          `::error file=${rel}::${locale} has ${extra.length} ${extra.length === 1 ? "key" : "keys"} in ${ns} that English does not`,
          ...extra.map((k) => `  extra: ${ns}.${k}`),
        );
      }
    }
  }
  return { exitCode, lines };
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const dir = path.resolve(
    path.dirname(fileURLToPath(import.meta.url)),
    "../messages",
  );
  const { exitCode, lines } = runCheck(dir);
  for (const line of lines) process.stdout.write(`${line}\n`);
  process.exit(exitCode);
}
