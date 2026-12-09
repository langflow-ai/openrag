import { describe, expect, it } from "vitest";
import { getEnabledLocales } from "./locales";

describe("getEnabledLocales", () => {
  it("defaults to English only", () => {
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
