import { afterEach, describe, expect, it, vi } from "vitest";
import {
  isDateRangeFilterEnabled,
  isDateRangeV2Enabled,
} from "./date-range-filter";

describe("isDateRangeFilterEnabled", () => {
  it.each([
    undefined,
    false,
    true,
    null,
  ])("is enabled for OSS regardless of the v2 flag (%s)", (dateRangeV2) => {
    expect(isDateRangeFilterEnabled("oss", { dateRangeV2 })).toBe(true);
  });

  it("is enabled for OSS without options", () => {
    expect(isDateRangeFilterEnabled("oss")).toBe(true);
  });

  it("is enabled for SaaS when the v2 flag is on", () => {
    expect(isDateRangeFilterEnabled("saas", { dateRangeV2: true })).toBe(true);
  });

  it.each([
    false,
    null,
    undefined,
  ])("is disabled for SaaS when the v2 flag is %s", (dateRangeV2) => {
    expect(isDateRangeFilterEnabled("saas", { dateRangeV2 })).toBe(false);
  });

  it("is disabled for SaaS without options", () => {
    expect(isDateRangeFilterEnabled("saas")).toBe(false);
  });

  it.each([
    "on_prem",
    "unknown",
    "",
    null,
    undefined,
  ])("is disabled for run mode %s even with the v2 flag", (runMode) => {
    expect(isDateRangeFilterEnabled(runMode, { dateRangeV2: true })).toBe(
      false,
    );
    expect(isDateRangeFilterEnabled(runMode)).toBe(false);
  });
});

describe("isDateRangeV2Enabled", () => {
  it.each(["oss", "saas"])("is enabled for %s with the flag", (runMode) => {
    expect(isDateRangeV2Enabled(runMode, true)).toBe(true);
  });

  it.each(["oss", "saas"])("is disabled for %s without the flag", (runMode) => {
    expect(isDateRangeV2Enabled(runMode, false)).toBe(false);
  });

  it.each([null, undefined])("is disabled when the flag is %s", (flag) => {
    expect(isDateRangeV2Enabled("oss", flag)).toBe(false);
    expect(isDateRangeV2Enabled("saas", flag)).toBe(false);
  });

  it("is disabled for on-prem even with the flag", () => {
    expect(isDateRangeV2Enabled("on_prem", true)).toBe(false);
  });

  it.each([
    null,
    undefined,
    "",
    "unknown",
  ])("is disabled for run mode %s", (runMode) => {
    expect(isDateRangeV2Enabled(runMode, true)).toBe(false);
  });
});

describe("IBM theme-dev cloud-brand exception", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  async function loadWithThemeDev(value: string) {
    vi.stubEnv("NEXT_PUBLIC_IBM_THEME_DEV", value);
    vi.resetModules();
    return import("./date-range-filter");
  }

  it("hides both gates for a cloud brand when the theme switch is on", async () => {
    const mod = await loadWithThemeDev("true");
    for (const runMode of ["oss", "saas"]) {
      expect(
        mod.isDateRangeFilterEnabled(runMode, {
          isCloudBrand: true,
          dateRangeV2: true,
        }),
      ).toBe(false);
      expect(
        mod.isDateRangeV2Enabled(runMode, true, { isCloudBrand: true }),
      ).toBe(false);
    }
  });

  it("does not hide a non-cloud brand when the theme switch is on", async () => {
    const mod = await loadWithThemeDev("true");
    expect(
      mod.isDateRangeFilterEnabled("saas", {
        isCloudBrand: false,
        dateRangeV2: true,
      }),
    ).toBe(true);
  });

  it("ignores the cloud brand when the theme switch is off", async () => {
    const mod = await loadWithThemeDev("false");
    expect(mod.isDateRangeFilterEnabled("oss", { isCloudBrand: true })).toBe(
      true,
    );
  });
});
