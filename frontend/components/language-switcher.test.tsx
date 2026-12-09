import { act, renderHook, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { setUserLocale } from "@/i18n/actions";
import { loadMessages } from "@/i18n/load-messages";
import type { Locale } from "@/i18n/locales";
import en from "@/messages/en.json";
import { renderWithProviders } from "@/test-utils/render";
import { mockRouter } from "@/test-utils/router";
import {
  I18nProvider,
  useEnabledLocales,
  usePendingLocale,
} from "./i18n-provider";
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

    // The failed choice was the only one pending, so the menu shows the real
    // locale again.
    await user.click(screen.getByRole("button", { name: "Change language" }));
    expect(
      await screen.findByRole("menuitemradio", { name: "English" }),
    ).toBeChecked();
  });

  it("applies a newer selection made while an earlier change is pending", async () => {
    const user = userEvent.setup();
    // The first change never settles, so the page never refreshes to fr.
    vi.mocked(setUserLocale).mockReturnValueOnce(new Promise(() => {}));
    renderWithProviders(<LanguageMenuButton />, { i18n: both });

    const trigger = screen.getByRole("button", { name: "Change language" });
    await user.click(trigger);
    await user.click(
      await screen.findByRole("menuitemradio", { name: "Français" }),
    );

    // The menu closed on selection; reopening shows the pending choice.
    await user.click(trigger);
    expect(
      await screen.findByRole("menuitemradio", { name: "Français" }),
    ).toBeChecked();
    await user.click(screen.getByRole("menuitemradio", { name: "English" }));

    expect(vi.mocked(setUserLocale).mock.calls).toEqual([["fr"], ["en"]]);
    await vi.waitFor(() => expect(mockRouter.refresh).toHaveBeenCalled());
  });

  it("keeps a newer pending choice when an older one for the same locale fails", async () => {
    const user = userEvent.setup();
    vi.spyOn(toast, "error").mockImplementation(vi.fn());
    let failFirst: (error: Error) => void = () => {};
    vi.mocked(setUserLocale)
      .mockReturnValueOnce(
        new Promise((_, reject) => {
          failFirst = reject;
        }),
      )
      .mockReturnValue(new Promise(() => {}));
    renderWithProviders(<LanguageMenuButton />, { i18n: both });

    const trigger = screen.getByRole("button", { name: "Change language" });
    const pick = async (name: string) => {
      await user.click(trigger);
      await user.click(await screen.findByRole("menuitemradio", { name }));
    };
    await pick("Français"); // A: fails below
    await pick("English"); // B: pending
    await pick("Français"); // C: pending, the latest choice

    await act(async () => failFirst(new Error("boom")));

    await user.click(trigger);
    expect(
      await screen.findByRole("menuitemradio", { name: "Français" }),
    ).toBeChecked();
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

describe("usePendingLocale", () => {
  it("clears the pending choice once the provider receives a new locale", async () => {
    const fr = await loadMessages("fr");
    let locale: Locale = "en";
    const { result, rerender } = renderHook(() => usePendingLocale(), {
      wrapper: ({ children }) => (
        <I18nProvider
          locale={locale}
          messages={locale === "fr" ? fr : en}
          enabledLocales={["en", "fr"]}
        >
          {children}
        </I18nProvider>
      ),
    });

    act(() => result.current[1]({ locale: "fr" }));
    expect(result.current[0]).toEqual({ locale: "fr" });

    locale = "fr";
    rerender();
    expect(result.current[0]).toBeNull();
  });
});
