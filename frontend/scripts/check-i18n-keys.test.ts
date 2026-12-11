import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { diffKeys, leafPaths, runCheck } from "./check-i18n-keys.mjs";

describe("diffKeys", () => {
  it("reports keys missing from the other locale", () => {
    expect(diffKeys({ a: { b: "x", c: "y" } }, { a: { b: "x" } })).toEqual({
      missing: ["a.c"],
      extra: [],
    });
  });

  it("reports keys that exist only in the other locale", () => {
    expect(diffKeys({ a: "x" }, { a: "x", z: { q: "y" } })).toEqual({
      missing: [],
      extra: ["z.q"],
    });
  });

  it("ignores empty nested objects", () => {
    expect(leafPaths({ a: {}, b: { c: {} } })).toEqual([]);
    expect(diffKeys({ a: {} }, { b: {} })).toEqual({ missing: [], extra: [] });
  });

  it("returns sorted paths", () => {
    expect(diffKeys({ b: "1", a: "2" }, {}).missing).toEqual(["a", "b"]);
  });
});

describe("runCheck", () => {
  function setup(files: Record<string, object>) {
    const dir = mkdtempSync(path.join(tmpdir(), "i18n-keys-"));
    mkdirSync(dir, { recursive: true });
    for (const [name, body] of Object.entries(files)) {
      writeFileSync(path.join(dir, name), JSON.stringify(body));
    }
    return dir;
  }

  it("warns for missing keys and exits 0", () => {
    const dir = setup({ "en.json": { a: "x", b: "y" }, "fr.json": { a: "x" } });
    try {
      const r = runCheck(dir);
      expect(r.exitCode).toBe(0);
      expect(r.lines.join("\n")).toContain("::warning");
      expect(r.lines.join("\n")).toContain("fr is missing 1 key\n");
      expect(r.lines.join("\n")).toContain("b");
    } finally {
      rmSync(dir, { recursive: true });
    }
  });

  it("errors for extra keys and exits 1", () => {
    const dir = setup({ "en.json": { a: "x" }, "fr.json": { a: "x", z: "y" } });
    try {
      const r = runCheck(dir);
      expect(r.exitCode).toBe(1);
      expect(r.lines.join("\n")).toContain("::error");
    } finally {
      rmSync(dir, { recursive: true });
    }
  });

  it("is silent when locales match", () => {
    const dir = setup({ "en.json": { a: "x" }, "fr.json": { a: "y" } });
    try {
      expect(runCheck(dir)).toEqual({ exitCode: 0, lines: [] });
    } finally {
      rmSync(dir, { recursive: true });
    }
  });
});
