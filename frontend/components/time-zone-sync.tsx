"use client";

import { useRouter } from "next/navigation";
import { useTimeZone } from "next-intl";
import { useEffect, useRef } from "react";
import { readBrowserCookie, writeBrowserCookie } from "@/i18n/browser-cookie";
import { TIME_ZONE_COOKIE } from "@/i18n/time-zone";

/**
 * Tells the server the browser's time zone, so dates render in the user's
 * zone on the server and in the browser alike. The server only learns the zone
 * from this cookie, so a new browser's first page renders in UTC; this saves
 * the zone and refreshes once. It also catches a zone change, such as after
 * travelling.
 */
export function TimeZoneSync() {
  const serverZone = useTimeZone();
  const router = useRouter();
  // A refresh keeps this component mounted, so the flag allows one attempt per
  // page load. If the server can't format the zone and answers with UTC again,
  // it stays at one. The cookie can't serve as that guard: another tab may
  // have just saved the same zone while this page still rendered in UTC.
  const attempted = useRef(false);

  useEffect(() => {
    if (attempted.current) return;
    const browserZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (!browserZone || browserZone === serverZone) return;
    attempted.current = true;
    if (readBrowserCookie(TIME_ZONE_COOKIE) !== browserZone) {
      writeBrowserCookie(TIME_ZONE_COOKIE, browserZone);
    }
    router.refresh();
  }, [serverZone, router]);

  return null;
}
