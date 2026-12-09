import { afterEach, describe, expect, it, vi } from "vitest";
import { getEnabledLocales, type Locale } from "./locales";
import { resolveLocale } from "./resolve-locale";

const both: Locale[] = ["en", "fr"];

describe("resolveLocale", () => {
  it("prefers an enabled cookie", () => {
    expect(resolveLocale({ cookie: "fr", enabled: both })).toBe("fr");
  });

  it("ignores a cookie that is not enabled", () => {
    expect(resolveLocale({ cookie: "fr", enabled: ["en"] })).toBe("en");
  });

  it("falls through an invalid cookie to the header", () => {
    expect(
      resolveLocale({ cookie: "xx", acceptLanguage: "fr", enabled: both }),
    ).toBe("fr");
  });

  it.each([
    ["fr-CA,fr;q=0.9,en;q=0.8", "fr"],
    ["de-DE,de;q=0.9", "en"],
    ["FR", "fr"],
    ["*", "en"],
    ["fr;q=0,en", "en"],
    ["", "en"],
    [null, "en"],
    [";;;q=abc", "en"],
    ["en;q=0.5,fr;q=0.9", "fr"],
  ])("header %j -> %s", (acceptLanguage, expected) => {
    expect(resolveLocale({ acceptLanguage, enabled: both })).toBe(expected);
  });

  it("keeps header order on ties", () => {
    expect(resolveLocale({ acceptLanguage: "fr,en", enabled: both })).toBe(
      "fr",
    );
    expect(resolveLocale({ acceptLanguage: "en,fr", enabled: both })).toBe(
      "en",
    );
  });
});

describe("getEnabledLocales", () => {
  afterEach(() => vi.unstubAllEnvs());

  it("defaults to en", () => {
    // Passing undefined falls back to the env var, so make sure it is unset.
    vi.stubEnv("OPENRAG_UI_LOCALES", undefined);
    expect(getEnabledLocales(undefined)).toEqual(["en"]);
  });

  it("trims, dedupes, drops unknown and keeps en first", () => {
    expect(getEnabledLocales("fr, en ,xx,fr")).toEqual(["en", "fr"]);
    expect(getEnabledLocales("fr")).toEqual(["en", "fr"]);
  });
});
