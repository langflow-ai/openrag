"use server";

import { cookies } from "next/headers";
import { getEnabledLocales, isLocale, LOCALE_COOKIE } from "./locales";

export async function setUserLocale(locale: string): Promise<void> {
  if (!isLocale(locale) || !getEnabledLocales().includes(locale)) return;
  (await cookies()).set(LOCALE_COOKIE, locale, {
    path: "/",
    maxAge: 60 * 60 * 24 * 365,
    sameSite: "lax",
  });
}
