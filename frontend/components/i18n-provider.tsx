"use client";

import { NextIntlClientProvider } from "next-intl";
import { createContext, type ReactNode, use } from "react";
import { formats } from "@/i18n/formats";
import type { Messages } from "@/i18n/load-messages";
import { DEFAULT_LOCALE, type Locale } from "@/i18n/locales";

const EnabledLocalesContext = createContext<Locale[]>([DEFAULT_LOCALE]);

export function I18nProvider({
  locale,
  messages,
  timeZone,
  enabledLocales,
  children,
}: {
  locale: Locale;
  messages: Messages;
  timeZone: string;
  enabledLocales: Locale[];
  children: ReactNode;
}) {
  return (
    <NextIntlClientProvider
      locale={locale}
      messages={messages}
      formats={formats}
      timeZone={timeZone}
    >
      <EnabledLocalesContext.Provider value={enabledLocales}>
        {children}
      </EnabledLocalesContext.Provider>
    </NextIntlClientProvider>
  );
}

export function useEnabledLocales(): Locale[] {
  return use(EnabledLocalesContext);
}
