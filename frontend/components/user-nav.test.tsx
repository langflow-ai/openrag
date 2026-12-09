import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { loadMessages } from "@/i18n/load-messages";
import type { Locale } from "@/i18n/locales";
import { authPresets } from "@/test-utils/fixtures/auth";
import { renderWithProviders } from "@/test-utils/render";
import { UserNav } from "./user-nav";

vi.mock("@/i18n/actions", () => ({ setUserLocale: vi.fn() }));

const themeState = vi.hoisted(() => ({
  theme: "light" as string,
  setTheme: vi.fn(),
}));
vi.mock("next-themes", () => ({ useTheme: () => themeState }));

const providers = ["brand", "unsavedChanges"] as const;
const both: { locale: Locale; enabledLocales: Locale[] } = {
  locale: "en",
  enabledLocales: ["en", "fr"],
};

describe("UserNav", () => {
  it("shows a Language submenu in the authenticated menu", async () => {
    const user = userEvent.setup();
    renderWithProviders(<UserNav />, {
      providers: [...providers],
      auth: authPresets.admin,
      i18n: both,
    });
    await user.click(await screen.findByRole("button"));
    expect(await screen.findByText("Theme")).toBeVisible();
    expect(await screen.findByText("v1.0.0")).toBeVisible();
    expect(
      await screen.findByRole("menuitem", { name: "Language" }),
    ).toBeVisible();
  });

  it("omits the Language submenu with one locale", async () => {
    const user = userEvent.setup();
    renderWithProviders(<UserNav />, {
      providers: [...providers],
      auth: authPresets.admin,
    });
    await user.click(await screen.findByRole("button"));
    expect(await screen.findByText("Theme")).toBeVisible();
    expect(screen.queryByRole("menuitem", { name: "Language" })).toBeNull();
  });

  it("shows theme and language buttons in no-auth mode", async () => {
    renderWithProviders(<UserNav />, {
      providers: [...providers],
      auth: authPresets.noAuthMode,
      i18n: both,
    });
    expect(
      await screen.findByRole("button", { name: "Toggle theme" }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Change language" }),
    ).toBeVisible();
  });

  it.each([
    ["light", "dark"],
    ["dark", "light"],
  ])("switches from %s to %s via the no-auth button", async (from, to) => {
    const user = userEvent.setup();
    themeState.theme = from;
    themeState.setTheme.mockClear();
    renderWithProviders(<UserNav />, {
      providers: [...providers],
      auth: authPresets.noAuthMode,
    });
    await user.click(
      await screen.findByRole("button", { name: "Toggle theme" }),
    );
    expect(themeState.setTheme).toHaveBeenCalledWith(to);
  });

  it("falls back to English for missing French strings", async () => {
    const user = userEvent.setup();
    renderWithProviders(<UserNav />, {
      providers: [...providers],
      auth: authPresets.admin,
      i18n: {
        locale: "fr",
        messages: await loadMessages("fr"),
        enabledLocales: ["en", "fr"],
      },
    });
    await user.click(await screen.findByRole("button"));
    expect(await screen.findByText("Logout")).toBeVisible();
  });
});
