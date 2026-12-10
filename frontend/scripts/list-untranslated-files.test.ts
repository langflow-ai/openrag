import path from "node:path";
import { describe, expect, it } from "vitest";
import {
  excludeGlobsFromReport,
  toExcludeGlob,
} from "./list-untranslated-files.mjs";

describe("excludeGlobsFromReport", () => {
  const frontendDir = path.resolve("/repo/frontend");
  const diag = (category: string, file: string) => ({
    category,
    location: { path: file },
  });

  it("keeps plugin diagnostics only, one sorted escaped glob per file", () => {
    const report = JSON.stringify({
      diagnostics: [
        diag("plugin", path.join(frontendDir, "components/b.tsx")),
        diag("plugin", path.join(frontendDir, "components/b.tsx")),
        diag(
          "lint/suspicious/noArrayIndexKey",
          path.join(frontendDir, "c.tsx"),
        ),
        diag(
          "plugin",
          path.join(frontendDir, "app/upload/[provider]/page.tsx"),
        ),
        diag("plugin", "components/a.tsx"),
      ],
    });

    expect(excludeGlobsFromReport(report, frontendDir)).toEqual([
      "!app/upload/\\[provider\\]/page.tsx",
      "!components/a.tsx",
      "!components/b.tsx",
    ]);
  });

  it("returns nothing when no file has plugin diagnostics", () => {
    expect(
      excludeGlobsFromReport(JSON.stringify({ diagnostics: [] }), frontendDir),
    ).toEqual([]);
  });
});

describe("toExcludeGlob", () => {
  it("prefixes a plain path with !", () => {
    expect(toExcludeGlob("components/header.tsx")).toBe(
      "!components/header.tsx",
    );
  });

  it("escapes Next.js dynamic route brackets", () => {
    expect(toExcludeGlob("app/upload/[provider]/page.tsx")).toBe(
      "!app/upload/\\[provider\\]/page.tsx",
    );
  });

  it("escapes every glob metacharacter", () => {
    expect(toExcludeGlob("a{b}*c?.tsx")).toBe("!a\\{b\\}\\*c\\?.tsx");
  });

  it("escapes a literal backslash so it cannot escape the next character", () => {
    // On POSIX a backslash is a valid file-name character, not a separator.
    if (path.sep !== "/") return;
    expect(toExcludeGlob("odd\\[name].tsx")).toBe("!odd\\\\\\[name\\].tsx");
  });

  it("normalizes platform separators to forward slashes", () => {
    const nested = ["app", "settings", "page.tsx"].join(path.sep);
    expect(toExcludeGlob(nested)).toBe("!app/settings/page.tsx");
  });
});
