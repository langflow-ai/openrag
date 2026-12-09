import path from "node:path";
import { describe, expect, it } from "vitest";
import { toExcludeGlob } from "./list-untranslated-files.mjs";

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
