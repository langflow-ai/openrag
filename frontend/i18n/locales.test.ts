import { afterEach, describe, expect, it, vi } from "vitest";
import { getEnabledLocales } from "./locales";

describe("getEnabledLocales", () => {
  afterEach(() => vi.unstubAllEnvs());

  it("defaults to English only", () => {
    // Passing undefined falls back to the env var, so make sure it is unset.
    vi.stubEnv("OPENRAG_UI_LOCALES", undefined);
    expect(getEnabledLocales(undefined)).toEqual(["en"]);
    expect(getEnabledLocales("")).toEqual(["en"]);
  });

  it("enables listed locales with English first", () => {
    expect(getEnabledLocales("fr,en")).toEqual(["en", "fr"]);
  });

  it("ignores case and whitespace", () => {
    expect(getEnabledLocales(" EN , FR ")).toEqual(["en", "fr"]);
  });

  it("reduces regional tags to the primary subtag", () => {
    expect(getEnabledLocales("fr-FR")).toEqual(["en", "fr"]);
    expect(getEnabledLocales("en-US,fr-CA")).toEqual(["en", "fr"]);
  });

  it("drops unknown locales", () => {
    expect(getEnabledLocales("de,xx")).toEqual(["en"]);
  });
});
