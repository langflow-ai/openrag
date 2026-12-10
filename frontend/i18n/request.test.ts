import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  cookie: undefined as string | undefined,
  acceptLanguage: null as string | null,
}));

vi.mock("next/headers", () => ({
  cookies: async () => ({
    get: (name: string) =>
      name === "NEXT_LOCALE" && state.cookie !== undefined
        ? { name, value: state.cookie }
        : undefined,
  }),
  headers: async () => ({
    get: (name: string) =>
      name === "accept-language" ? state.acceptLanguage : null,
  }),
}));

// The react-server build of getRequestConfig returns the factory unchanged;
// the default (client) build used under vitest throws, so mirror the former.
vi.mock("next-intl/server", () => ({
  getRequestConfig: <T>(factory: T) => factory,
}));

import en from "@/messages/en.json";
import fr from "@/messages/fr.json";
import requestConfig from "./request";

const run = () =>
  (
    requestConfig as unknown as () => Promise<{
      locale: string;
      messages: Record<string, unknown>;
    }>
  )();

describe("i18n/request", () => {
  beforeEach(() => {
    state.cookie = undefined;
    state.acceptLanguage = null;
    vi.stubEnv("OPENRAG_UI_LOCALES", "en,fr");
  });
  afterEach(() => vi.unstubAllEnvs());

  it("defaults to English", async () => {
    const config = await run();
    expect(config.locale).toBe("en");
    expect(config.messages).toEqual(en);
  });

  it("uses the locale cookie", async () => {
    state.cookie = "fr";
    expect((await run()).locale).toBe("fr");
  });

  it("falls back to Accept-Language without a cookie", async () => {
    state.acceptLanguage = "fr-FR,fr;q=0.9,en;q=0.8";
    expect((await run()).locale).toBe("fr");
  });

  it("ignores a locale that is not enabled", async () => {
    vi.stubEnv("OPENRAG_UI_LOCALES", "en");
    state.cookie = "fr";
    expect((await run()).locale).toBe("en");
  });

  it("merges English messages under the requested locale", async () => {
    state.cookie = "fr";
    const { messages } = await run();
    const settings = messages.settings as { nav: Record<string, string> };
    // French overrides land, and untranslated English keys are filled in.
    expect(settings.nav.connectors).toBe(fr.settings.nav.connectors);
    expect(settings.nav.connectors).not.toBe(en.settings.nav.connectors);
    expect(messages.userNav).toEqual(en.userNav);
    // Every English top-level namespace is present after the merge.
    expect(Object.keys(messages).sort()).toEqual(Object.keys(en).sort());
  });
});
