import type { formats } from "./i18n/formats";
import type { Locale } from "./i18n/locales";
import type en from "./messages/en";

declare module "next-intl" {
  interface AppConfig {
    Locale: Locale;
    Messages: typeof en;
    Formats: typeof formats;
  }
}
