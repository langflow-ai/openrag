import { renderHook, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { setUserLocale } from "@/i18n/actions";
import { loadMessages } from "@/i18n/load-messages";
import type { Locale } from "@/i18n/locales";
import en from "@/messages/en.json";
import { renderWithProviders } from "@/test-utils/render";
import { mockRouter } from "@/test-utils/router";
import { I18nProvider, useEnabledLocales } from "./i18n-provider";
import { LanguageMenuButton, LanguageSubmenu } from "./language-switcher";
import { DropdownMenu, DropdownMenuContent } from "./ui/dropdown-menu";

vi.mock("@/i18n/actions", () => ({ setUserLocale: vi.fn() }));

const both: { locale: Locale; enabledLocales: Locale[] } = {
  locale: "en",
  enabledLocales: ["en", "fr"],
};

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
  beforeEach(() => vi.mocked(setUserLocale).mockClear());

  it("renders nothing with a single enabled locale", () => {
    const { container } = renderWithProviders(<LanguageMenuButton />);
    expect(container).toBeEmptyDOMElement();
  });

  it("lists languages in their own names and switches on selection", async () => {
    const user = userEvent.setup();
    renderWithProviders(<LanguageMenuButton />, { i18n: both });

    await user.click(screen.getByRole("button", { name: "Change language" }));
    expect(
      await screen.findByRole("menuitemradio", { name: "English" }),
    ).toBeChecked();
    await user.click(screen.getByRole("menuitemradio", { name: "Français" }));

    expect(setUserLocale).toHaveBeenCalledWith("fr");
    await vi.waitFor(() => expect(mockRouter.refresh).toHaveBeenCalled());
  });
});

describe("LanguageMenuButton failures and no-ops", () => {
  beforeEach(() => {
    vi.mocked(setUserLocale).mockReset();
    mockRouter.refresh.mockClear();
  });

  it("toasts and skips refresh when setUserLocale rejects", async () => {
    const user = userEvent.setup();
    const toastError = vi.spyOn(toast, "error").mockImplementation(vi.fn());
    vi.mocked(setUserLocale).mockRejectedValue(new Error("boom"));
    renderWithProviders(<LanguageMenuButton />, { i18n: both });

    await user.click(screen.getByRole("button", { name: "Change language" }));
    await user.click(
      await screen.findByRole("menuitemradio", { name: "Français" }),
    );

    await vi.waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Couldn't change the language. Try again.",
      ),
    );
    expect(mockRouter.refresh).not.toHaveBeenCalled();
  });

  it("does nothing when re-selecting the current locale", async () => {
    const user = userEvent.setup();
    renderWithProviders(<LanguageMenuButton />, { i18n: both });

    await user.click(screen.getByRole("button", { name: "Change language" }));
    await user.click(
      await screen.findByRole("menuitemradio", { name: "English" }),
    );

    expect(setUserLocale).not.toHaveBeenCalled();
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
        <I18nProvider locale="en" messages={en} enabledLocales={["en", "fr"]}>
          {children}
        </I18nProvider>
      ),
    });
    expect(result.current).toEqual(["en", "fr"]);
  });
});
