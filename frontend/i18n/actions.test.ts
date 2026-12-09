import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const set = vi.fn();
vi.mock("next/headers", () => ({
  cookies: async () => ({ set }),
}));

import { setUserLocale } from "./actions";

describe("setUserLocale", () => {
  beforeEach(() => set.mockClear());
  afterEach(() => vi.unstubAllEnvs());

  it("sets the NEXT_LOCALE cookie for an enabled locale", async () => {
    vi.stubEnv("OPENRAG_UI_LOCALES", "en,fr");
    await setUserLocale("fr");
    expect(set).toHaveBeenCalledWith("NEXT_LOCALE", "fr", {
      path: "/",
      maxAge: 31536000,
      sameSite: "lax",
    });
  });

  it("ignores a locale that is not enabled", async () => {
    vi.stubEnv("OPENRAG_UI_LOCALES", "");
    await setUserLocale("fr");
    expect(set).not.toHaveBeenCalled();
  });

  it("ignores an unknown locale", async () => {
    vi.stubEnv("OPENRAG_UI_LOCALES", "en,fr");
    await setUserLocale("xx");
    expect(set).not.toHaveBeenCalled();
  });
});
