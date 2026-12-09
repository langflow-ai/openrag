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

const frontendDir = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
);
const biome = path.join(frontendDir, "node_modules/.bin/biome");
const plugin = path.join(frontendDir, "biome-plugins/no-literal-ui-text.grit");

// A throwaway config (outside the project, so it is the only root config)
// that applies just the plugin to every non-test .tsx file. Globs are absolute
// because the config lives outside the frontend dir.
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

  const { diagnostics } = JSON.parse(stdout);
  const files = new Set(
    diagnostics
      .filter((d) => d.category === "plugin")
      .map((d) => path.relative(frontendDir, d.location.path)),
  );
  // Paths like app/upload/[provider]/page.tsx contain glob metacharacters
  // (Next.js dynamic routes); Biome rejects bare `[]`, so escape them.
  const escapeGlob = (file) => file.replace(/[[\]]/g, "\\$&");
  for (const file of [...files].sort()) {
    process.stdout.write(`${JSON.stringify(`!${escapeGlob(file)}`)},\n`);
  }
} finally {
  rmSync(configDir, { recursive: true, force: true });
}
