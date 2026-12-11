"use client";

import { Globe } from "lucide-react";
import { useRouter } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useIsCloudBrand } from "@/contexts/brand-context";
import { readBrowserCookie, writeBrowserCookie } from "@/i18n/browser-cookie";
import { isLocale, LOCALE_COOKIE, LOCALES, type Locale } from "@/i18n/locales";
import { useEnabledLocales } from "./i18n-provider";

// Each language's name in its own language ("English", "Français"), built once
// because Intl.DisplayNames is expensive to construct.
const LANGUAGE_NAMES = {} as Record<Locale, string>;
for (const locale of LOCALES) {
  const name =
    new Intl.DisplayNames([locale], { type: "language" }).of(locale) ?? locale;
  LANGUAGE_NAMES[locale] =
    name.charAt(0).toLocaleUpperCase(locale) + name.slice(1);
}

function useLanguageChoice() {
  const locales = useEnabledLocales();
  const current = useLocale();
  const router = useRouter();

  // The server ignores a cookie that names a locale not in OPENRAG_UI_LOCALES,
  // so it needs no validation here.
  const choose = (value: string) => {
    // Until the refresh lands, useLocale() still reports the old locale, so a
    // newer choice must be compared with the saved one too. Skip only when
    // both agree; a cookie the page hasn't caught up with still refreshes.
    const saved = readBrowserCookie(LOCALE_COOKIE) ?? current;
    if (!isLocale(value) || (value === saved && value === current)) return;
    writeBrowserCookie(LOCALE_COOKIE, value);
    router.refresh();
  };

  return { locales, current, choose };
}

function LanguageRadioItems() {
  const { locales, current, choose } = useLanguageChoice();
  return (
    <DropdownMenuRadioGroup value={current} onValueChange={choose}>
      {locales.map((l) => (
        <DropdownMenuRadioItem key={l} value={l}>
          {LANGUAGE_NAMES[l]}
        </DropdownMenuRadioItem>
      ))}
    </DropdownMenuRadioGroup>
  );
}

export function LanguageSubmenu() {
  const t = useTranslations("userNav");
  const locales = useEnabledLocales();
  if (locales.length < 2) return null;

  return (
    <>
      <DropdownMenuSub>
        <DropdownMenuSubTrigger className="flex items-center justify-between pl-3 pr-2 h-9">
          <span className="text-sm">{t("language")}</span>
        </DropdownMenuSubTrigger>
        <DropdownMenuSubContent>
          <LanguageRadioItems />
        </DropdownMenuSubContent>
      </DropdownMenuSub>
      <DropdownMenuSeparator className="m-0" />
    </>
  );
}

export function LanguageMenuButton() {
  const t = useTranslations("userNav");
  const locales = useEnabledLocales();
  const isCloudBrand = useIsCloudBrand();
  if (locales.length < 2) return null;

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={t("changeLanguage")}
          className="flex justify-center items-center h-8 w-8 rounded-md hover:bg-muted"
        >
          <Globe
            size={16}
            className={
              isCloudBrand ? "text-foreground" : "text-muted-foreground"
            }
          />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <LanguageRadioItems />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
