"use client";

import { Globe } from "lucide-react";
import { useRouter } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { useTransition } from "react";
import { toast } from "sonner";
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
import { setUserLocale } from "@/i18n/actions";
import { isLocale, LOCALES, type Locale } from "@/i18n/locales";
import { useEnabledLocales, usePendingLocale } from "./i18n-provider";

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
  const active = useLocale();
  const [pending, setPending] = usePendingLocale();
  const router = useRouter();
  const t = useTranslations("userNav");
  const [, startTransition] = useTransition();

  // Until the refresh lands, the last choice counts as the current one, so a
  // newer choice made meanwhile is sent too. Server actions run one at a time,
  // so the last choice is the cookie that sticks.
  const current = pending?.locale ?? active;

  const choose = (value: string) => {
    if (!isLocale(value) || value === current) return;
    const choice = { locale: value };
    setPending(choice);
    startTransition(async () => {
      try {
        await setUserLocale(value);
      } catch {
        // Only undo this choice; a newer one made meanwhile stays pending.
        setPending((latest) => (latest === choice ? null : latest));
        toast.error(t("changeLanguageFailed"));
        return;
      }
      router.refresh();
    });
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
