import { renderHook, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { loadMessages } from "@/i18n/load-messages";
import type { Locale } from "@/i18n/locales";
import en from "@/messages/en";
import { renderWithProviders } from "@/test-utils/render";
import { mockRouter } from "@/test-utils/router";
import { I18nProvider, useEnabledLocales } from "./i18n-provider";
import { LanguageMenuButton, LanguageSubmenu } from "./language-switcher";
import { DropdownMenu, DropdownMenuContent } from "./ui/dropdown-menu";

const both: { locale: Locale; enabledLocales: Locale[] } = {
  locale: "en",
  enabledLocales: ["en", "fr"],
};

function clearLocaleCookie() {
  document.cookie = "NEXT_LOCALE=; path=/; max-age=0";
}

function Submenu() {
  return (
    <DropdownMenu open>
      <DropdownMenuContent>
        <LanguageSubmenu />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

describe("LanguageMenuButton", () => {
  beforeEach(() => {
    clearLocaleCookie();
    mockRouter.refresh.mockClear();
  });
  afterEach(clearLocaleCookie);

  it("renders nothing with a single enabled locale", () => {
    const { container } = renderWithProviders(<LanguageMenuButton />);
    expect(container).toBeEmptyDOMElement();
  });

  it("lists languages in their own names, saves the choice and refreshes", async () => {
    const user = userEvent.setup();
    renderWithProviders(<LanguageMenuButton />, { i18n: both });

    await user.click(screen.getByRole("button", { name: "Change language" }));
    expect(
      await screen.findByRole("menuitemradio", { name: "English" }),
    ).toBeChecked();
    await user.click(screen.getByRole("menuitemradio", { name: "Français" }));

    expect(document.cookie).toContain("NEXT_LOCALE=fr");
    expect(mockRouter.refresh).toHaveBeenCalledOnce();
  });

  it("saves a newer choice made before the refresh lands", async () => {
    const user = userEvent.setup();
    // The refresh never re-renders with fr, so useLocale() stays "en".
    renderWithProviders(<LanguageMenuButton />, { i18n: both });

    const trigger = screen.getByRole("button", { name: "Change language" });
    await user.click(trigger);
    await user.click(
      await screen.findByRole("menuitemradio", { name: "Français" }),
    );
    await user.click(trigger);
    await user.click(
      await screen.findByRole("menuitemradio", { name: "English" }),
    );

    expect(document.cookie).toContain("NEXT_LOCALE=en");
    expect(mockRouter.refresh).toHaveBeenCalledTimes(2);
  });

  it("refreshes when the saved choice hasn't reached the page yet", async () => {
    const user = userEvent.setup();
    // A refresh that never landed: the cookie says fr, the page is still en.
    document.cookie = "NEXT_LOCALE=fr; path=/";
    renderWithProviders(<LanguageMenuButton />, { i18n: both });

    await user.click(screen.getByRole("button", { name: "Change language" }));
    await user.click(
      await screen.findByRole("menuitemradio", { name: "Français" }),
    );

    expect(document.cookie).toContain("NEXT_LOCALE=fr");
    expect(mockRouter.refresh).toHaveBeenCalledOnce();
  });

  it("does nothing when re-selecting the current locale", async () => {
    const user = userEvent.setup();
    renderWithProviders(<LanguageMenuButton />, { i18n: both });

    await user.click(screen.getByRole("button", { name: "Change language" }));
    await user.click(
      await screen.findByRole("menuitemradio", { name: "English" }),
    );

    expect(document.cookie).not.toContain("NEXT_LOCALE");
    expect(mockRouter.refresh).not.toHaveBeenCalled();
  });
});

describe("LanguageSubmenu", () => {
  it("renders nothing with a single enabled locale", () => {
    renderWithProviders(<Submenu />);
    expect(screen.queryByText("Language")).toBeNull();
  });

  it("opens a radio list; French locale falls back to English for missing keys", async () => {
    const user = userEvent.setup();
    renderWithProviders(<Submenu />, {
      i18n: {
        locale: "fr",
        messages: await loadMessages("fr"),
        enabledLocales: ["en", "fr"],
      },
    });
    await user.click(await screen.findByRole("menuitem", { name: "Language" }));
    expect(
      await screen.findByRole("menuitemradio", { name: "Français" }),
    ).toBeChecked();
  });
});

describe("useEnabledLocales", () => {
  it("reflects the provider value", () => {
    const { result } = renderHook(() => useEnabledLocales(), {
      wrapper: ({ children }) => (
        <I18nProvider
          locale="en"
          messages={en}
          timeZone="UTC"
          enabledLocales={["en", "fr"]}
        >
          {children}
        </I18nProvider>
      ),
    });
    expect(result.current).toEqual(["en", "fr"]);
  });
});
