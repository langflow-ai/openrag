import { describe, expect, it } from "vitest";
import { DEFAULT_TIME_ZONE, resolveTimeZone } from "./time-zone";

describe("resolveTimeZone", () => {
  it("defaults to UTC without a cookie", () => {
    expect(resolveTimeZone(undefined)).toBe(DEFAULT_TIME_ZONE);
    expect(resolveTimeZone("")).toBe(DEFAULT_TIME_ZONE);
  });

  it("uses a valid IANA zone", () => {
    expect(resolveTimeZone("America/New_York")).toBe("America/New_York");
  });

  it("returns the zone as the browser saved it, not the runtime's alias", () => {
    expect(resolveTimeZone("Asia/Kolkata")).toBe("Asia/Kolkata");
    expect(resolveTimeZone("Europe/Kyiv")).toBe("Europe/Kyiv");
  });

  it("falls back to UTC for an unknown zone", () => {
    expect(resolveTimeZone("Mars/Olympus_Mons")).toBe(DEFAULT_TIME_ZONE);
  });
});
