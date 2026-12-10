"use client";

// Reference pattern for converting components to next-intl: keys live in messages/en/settings.json under nav.
// Use const t = useTranslations("settings.nav") then t(key). Keys are typed from
// the English messages, so a typo fails tsc.

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import { useGetSettingsQuery } from "@/app/api/queries/useGetSettingsQuery";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/settings-tabs";
import { useAuth } from "@/contexts/auth-context";
import { useIsCloudBrand } from "@/contexts/brand-context";
import { useSettingsTabAccess } from "@/hooks/use-permissions";
import type { Messages } from "@/i18n/load-messages";
import {
  canAccessConnectorAccessTab,
  canShowRbacGatedSettingsTab,
} from "@/lib/brand";
import { cn } from "@/lib/utils";

type NavLabelKey = keyof Messages["settings"]["nav"];

const TABS = [
  { value: "connectors", labelKey: "connectors" },
  { value: "providers", labelKey: "providers", perm: "providers:write" },
  { value: "ingestion", labelKey: "ingestion", perm: "config:write" },
  { value: "agent", labelKey: "agent", perm: "config:write" },
  { value: "advanced", labelKey: "advanced", perm: "config:write" },
  { value: "api-keys", labelKey: "apiKeys", apiKeysTab: true },
  {
    value: "connector-access",
    labelKey: "connectorAccess",
    perm: "connectors:manage:access",
  },
] as const satisfies readonly ({ labelKey: NavLabelKey } & Record<
  string,
  unknown
>)[];

export function SettingsNav() {
  const t = useTranslations("settings.nav");
  const pathname = usePathname();
  const { isAuthenticated, isNoAuthMode, isIbmAuthMode } = useAuth();
  const isCloudBrand = useIsCloudBrand();
  const tabAccess = useSettingsTabAccess();
  const { data: settings } = useGetSettingsQuery({
    enabled: isAuthenticated || isNoAuthMode,
  });

  const currentTab = pathname.split("/").pop() ?? "connectors";

  const visibleTabs = TABS.filter((tab) => {
    if (tab.value === "advanced" && settings?.langflow_configurable === false) {
      return false;
    }
    if (tab.value === "connector-access") {
      return canAccessConnectorAccessTab(tabAccess);
    }
    if ("perm" in tab) return canShowRbacGatedSettingsTab(tab.perm, tabAccess);
    if ("apiKeysTab" in tab)
      return (isAuthenticated || isNoAuthMode) && !isIbmAuthMode;
    return true;
  });

  return (
    <Tabs value={currentTab}>
      <TabsList
        variant={isCloudBrand ? "line" : "default"}
        className={cn(!isCloudBrand && "mb-6 p-2 rounded-full")}
      >
        {visibleTabs.map((tab) => (
          <TabsTrigger
            key={tab.value}
            value={tab.value}
            asChild
            className={cn(!isCloudBrand && "p-3 rounded-full")}
          >
            <Link href={`/settings/${tab.value}`}>{t(tab.labelKey)}</Link>
          </TabsTrigger>
        ))}
      </TabsList>
    </Tabs>
  );
}
