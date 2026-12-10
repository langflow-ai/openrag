"use client";

import { useRouter } from "next/navigation";
import { useTimeZone } from "next-intl";
import { useEffect } from "react";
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

  useEffect(() => {
    const browserZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (!browserZone || browserZone === serverZone) return;
    // The cookie already holds this zone but the server still answered with
    // another one, so it can't format this zone. Refreshing would loop.
    if (readBrowserCookie(TIME_ZONE_COOKIE) === browserZone) return;
    writeBrowserCookie(TIME_ZONE_COOKIE, browserZone);
    router.refresh();
  }, [serverZone, router]);

  return null;
}
