"use client";

import { NextIntlClientProvider } from "next-intl";
import { createContext, type ReactNode, use, useState } from "react";
import type { Messages } from "@/i18n/load-messages";
import { DEFAULT_LOCALE, type Locale } from "@/i18n/locales";

const EnabledLocalesContext = createContext<Locale[]>([DEFAULT_LOCALE]);

// The locale the user last chose while the page has not refreshed into it yet.
// Held here, above the menus, because menu content unmounts when it closes.
const PendingLocaleContext = createContext<
  [Locale | null, (locale: Locale | null) => void]
>([null, () => {}]);

export function I18nProvider({
  locale,
  messages,
  enabledLocales,
  children,
}: {
  locale: Locale;
  messages: Messages;
  enabledLocales: Locale[];
  children: ReactNode;
}) {
  const pending = useState<Locale | null>(null);
  // A refresh delivered a locale, so the pending choice has landed (or been
  // superseded); stop overriding the real one.
  const [renderedLocale, setRenderedLocale] = useState(locale);
  if (locale !== renderedLocale) {
    setRenderedLocale(locale);
    pending[1](null);
  }
  return (
    <NextIntlClientProvider locale={locale} messages={messages}>
      <EnabledLocalesContext.Provider value={enabledLocales}>
        <PendingLocaleContext.Provider value={pending}>
          {children}
        </PendingLocaleContext.Provider>
      </EnabledLocalesContext.Provider>
    </NextIntlClientProvider>
  );
}

export function useEnabledLocales(): Locale[] {
  return use(EnabledLocalesContext);
}

export function usePendingLocale() {
  return use(PendingLocaleContext);
}
