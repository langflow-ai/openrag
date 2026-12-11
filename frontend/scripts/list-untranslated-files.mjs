#!/usr/bin/env node
// Lists .tsx files that still contain hard-coded UI text, per the
// biome-plugins/no-literal-ui-text.grit rule, as sorted `"!path",` lines.
//
// The `overrides` entry in biome.json that applies the rule excludes these
// files so existing debt does not fail lint. Delete lines from that
// list as files are converted to next-intl. Re-run this script to regenerate
// the list, and paste the output into that override's `includes`.
//
// Usage: node scripts/list-untranslated-files.mjs

import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

/**
 * Turns a path relative to the frontend dir into a Biome exclude glob that
 * matches exactly that file. Separators are normalized to `/` (Biome globs use
 * forward slashes on every platform), then backslash and every glob
 * metacharacter are escaped in one pass, so paths such as Next.js dynamic
 * routes (`app/upload/[provider]/page.tsx`) match literally.
 */
export function toExcludeGlob(relativePath) {
  const posixPath = relativePath.split(path.sep).join("/");
  return `!${posixPath.replace(/[\\[\]{}*?]/g, "\\$&")}`;
}

/**
 * Turns Biome's JSON report into the sorted, de-duplicated exclude globs for
 * the files that have plugin diagnostics. Diagnostic paths may be absolute or
 * relative to the frontend dir.
 */
export function excludeGlobsFromReport(reportJson, frontendDir) {
  const { diagnostics } = JSON.parse(reportJson);
  const files = new Set(
    diagnostics
      .filter((d) => d.category === "plugin")
      .map((d) =>
        path.relative(frontendDir, path.resolve(frontendDir, d.location.path)),
      ),
  );
  return [...files].sort().map(toExcludeGlob);
}

/** Exclude globs for every .tsx file the plugin currently flags. */
export function listUntranslatedFiles() {
  const frontendDir = path.resolve(
    path.dirname(fileURLToPath(import.meta.url)),
    "..",
  );
  const biome = path.join(frontendDir, "node_modules/.bin/biome");
  const plugin = path.join(
    frontendDir,
    "biome-plugins/no-literal-ui-text.grit",
  );

  // A throwaway config (outside the project, so it is the only root config)
  // that applies just the plugin to every non-test .tsx file. Globs are
  // absolute because the config lives outside the frontend dir.
  const configDir = mkdtempSync(path.join(tmpdir(), "list-untranslated-"));
  try {
    writeFileSync(
      path.join(configDir, "biome.json"),
      JSON.stringify({
        linter: { rules: { recommended: false } },
        formatter: { enabled: false },
        assist: { enabled: false },
        files: { ignoreUnknown: true },
        overrides: [
          {
            includes: [
              `${frontendDir}/**/*.tsx`,
              "!**/*.test.tsx",
              `!${frontendDir}/tests/**`,
              `!${frontendDir}/biome-plugins/__fixtures__/**`,
            ],
            plugins: [plugin],
          },
        ],
      }),
    );

    let stdout;
    try {
      stdout = execFileSync(
        biome,
        [
          "lint",
          "--config-path",
          configDir,
          "--reporter=json",
          "--max-diagnostics=none",
          ".",
        ],
        {
          cwd: frontendDir,
          encoding: "utf8",
          maxBuffer: 256 * 1024 * 1024,
          stdio: ["ignore", "pipe", "pipe"],
        },
      );
    } catch (error) {
      // Biome exits non-zero when it reports errors; the JSON is still on stdout.
      stdout = error.stdout;
      if (!stdout) throw error;
    }

    return excludeGlobsFromReport(stdout, frontendDir);
  } finally {
    rmSync(configDir, { recursive: true, force: true });
  }
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  for (const glob of listUntranslatedFiles()) {
    process.stdout.write(`${JSON.stringify(glob)},\n`);
  }
}
