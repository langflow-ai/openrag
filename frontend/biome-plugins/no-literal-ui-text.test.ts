import { execFileSync } from "node:child_process";
import { copyFileSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterAll, beforeAll, describe, expect, it } from "vitest";

const frontendDir = path.resolve(import.meta.dirname, "..");
const biome = path.join(frontendDir, "node_modules/.bin/biome");
const pluginPath = path.join(import.meta.dirname, "no-literal-ui-text.grit");
const fixturesDir = path.join(import.meta.dirname, "__fixtures__");

type Diagnostic = { category: string; message: string };

// Biome rejects a second root config nested under the project root, and the
// main biome.json excludes the fixtures dir. So the fixtures are copied to a
// temp dir outside the project, next to a config that enables only this plugin
// (absolute path), and biome runs from there. Biome exits non-zero when it
// reports errors, so read stdout from the thrown error in that case.
let sandbox: string;

beforeAll(() => {
  sandbox = mkdtempSync(path.join(tmpdir(), "no-literal-ui-text-"));
  for (const file of ["flagged.tsx", "allowed.tsx"]) {
    copyFileSync(path.join(fixturesDir, file), path.join(sandbox, file));
  }
  writeFileSync(
    path.join(sandbox, "biome.json"),
    JSON.stringify({
      linter: { rules: { recommended: false } },
      formatter: { enabled: false },
      assist: { enabled: false },
      overrides: [{ includes: ["**/*.tsx"], plugins: [pluginPath] }],
    }),
  );
});

afterAll(() => {
  rmSync(sandbox, { recursive: true, force: true });
});

function lint(file: string): Diagnostic[] {
  let stdout: string;
  try {
    stdout = execFileSync(biome, ["lint", "--reporter=json", file], {
      cwd: sandbox,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
    });
  } catch (error) {
    stdout = (error as { stdout: string }).stdout;
  }
  return (JSON.parse(stdout) as { diagnostics: Diagnostic[] }).diagnostics;
}

const pluginDiagnostics = (file: string) =>
  lint(file).filter((d) => d.message.startsWith("Hard-coded UI text"));

describe("no-literal-ui-text plugin", () => {
  it("flags hard-coded JSX text and string props", { timeout: 30_000 }, () => {
    expect(pluginDiagnostics("flagged.tsx")).toHaveLength(14);
  });

  it("allows translated text, punctuation, and non-UI props", {
    timeout: 30_000,
  }, () => {
    expect(pluginDiagnostics("allowed.tsx")).toHaveLength(0);
  });
});
