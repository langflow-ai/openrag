#!/usr/bin/env node
/**
 * Translation key report.
 *
 * Compares messages/en.json (the source of truth) with every other
 * messages/<locale>.json.
 *   - Keys missing from a locale: `::warning` only. Locales may be incomplete
 *     while a translation is in progress.
 *   - Keys present in a locale but not in en.json: `::error`, exit 1. These are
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

/** Returns the annotation lines to print and the process exit code. */
export function runCheck(messagesDir) {
  const read = (file) =>
    JSON.parse(readFileSync(path.join(messagesDir, file), "utf8"));
  const base = read("en.json");
  const lines = [];
  let exitCode = 0;
  const others = readdirSync(messagesDir)
    .filter((f) => f.endsWith(".json") && f !== "en.json")
    .sort();
  for (const file of others) {
    const locale = path.basename(file, ".json");
    const { missing, extra } = diffKeys(base, read(file));
    const rel = `frontend/messages/${file}`;
    if (missing.length > 0) {
      lines.push(
        `::warning file=${rel}::${locale} is missing ${missing.length} ${missing.length === 1 ? "key" : "keys"}`,
        ...missing.map((k) => `  missing: ${k}`),
      );
    }
    if (extra.length > 0) {
      exitCode = 1;
      lines.push(
        `::error file=${rel}::${locale} has ${extra.length} ${extra.length === 1 ? "key" : "keys"} not in en.json`,
        ...extra.map((k) => `  extra: ${k}`),
      );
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
