import { cookies, headers } from "next/headers";
import { getRequestConfig } from "next-intl/server";
import { formats } from "./formats";
import { loadMessages } from "./load-messages";
import { getEnabledLocales, LOCALE_COOKIE } from "./locales";
import { resolveLocale } from "./resolve-locale";
import { resolveTimeZone, TIME_ZONE_COOKIE } from "./time-zone";

export default getRequestConfig(async () => {
  const [cookieStore, headerStore] = await Promise.all([cookies(), headers()]);
  const locale = resolveLocale({
    cookie: cookieStore.get(LOCALE_COOKIE)?.value,
    acceptLanguage: headerStore.get("accept-language"),
    enabled: getEnabledLocales(),
  });
  return {
    locale,
    formats,
    messages: await loadMessages(locale),
    timeZone: resolveTimeZone(cookieStore.get(TIME_ZONE_COOKIE)?.value),
  };
});
