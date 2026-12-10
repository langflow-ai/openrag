import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithProviders } from "@/test-utils/render";
import { mockRouter } from "@/test-utils/router";
import { TimeZoneSync } from "./time-zone-sync";

const BROWSER_ZONE = "America/New_York";

function clearCookie() {
  document.cookie = "NEXT_TIMEZONE=; path=/; max-age=0";
}

describe("TimeZoneSync", () => {
  beforeEach(() => {
    clearCookie();
    mockRouter.refresh.mockClear();
    const original = Intl.DateTimeFormat.prototype.resolvedOptions;
    vi.spyOn(
      Intl.DateTimeFormat.prototype,
      "resolvedOptions",
    ).mockImplementation(function (this: Intl.DateTimeFormat) {
      return { ...original.call(this), timeZone: BROWSER_ZONE };
    });
  });
  afterEach(() => {
    vi.restoreAllMocks();
    clearCookie();
  });

  it("saves the browser zone and refreshes when the server used another", () => {
    renderWithProviders(<TimeZoneSync />, {
      i18n: { locale: "en", timeZone: "UTC" },
    });
    expect(document.cookie).toContain(`NEXT_TIMEZONE=${BROWSER_ZONE}`);
    expect(mockRouter.refresh).toHaveBeenCalledOnce();
  });

  it("does nothing when the server already used the browser zone", () => {
    renderWithProviders(<TimeZoneSync />, {
      i18n: { locale: "en", timeZone: BROWSER_ZONE },
    });
    expect(document.cookie).not.toContain("NEXT_TIMEZONE");
    expect(mockRouter.refresh).not.toHaveBeenCalled();
  });

  it("does not refresh again when the server ignored the saved zone", () => {
    document.cookie = `NEXT_TIMEZONE=${BROWSER_ZONE}; path=/`;
    renderWithProviders(<TimeZoneSync />, {
      i18n: { locale: "en", timeZone: "UTC" },
    });
    expect(mockRouter.refresh).not.toHaveBeenCalled();
  });
});
