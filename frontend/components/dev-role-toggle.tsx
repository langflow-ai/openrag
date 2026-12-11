"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { toast } from "sonner";
import {
  CONNECTOR_USER_ACCESS_KEY,
  connectorsQueryFilter,
} from "@/app/api/queries/useGetConnectorsQuery";
import { useAuth } from "@/contexts/auth-context";
import { useBrand } from "@/contexts/brand-context";
import type { Messages } from "@/i18n/load-messages";
import { apiClient } from "@/lib/api-client";
import { IBM_THEME_DEV } from "@/lib/brand";

/** The backend's own error text, if the response carries one. */
function parseApiError(result: Record<string, unknown>): string | null {
  if (typeof result.error === "string") return result.error;
  const detail = result.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const msg = detail
      .flatMap((d) =>
        typeof d === "object" && d && "msg" in d ? [String(d.msg)] : [],
      )
      .join("; ");
    if (msg) return msg;
  }
  return null;
}

type DevRoleLabelKey = keyof Messages["app"]["devRoleToggle"]["roles"];

const DEV_ROLES = [
  { value: "admin", labelKey: "admin" },
  { value: "developer", labelKey: "developer" },
  { value: "user", labelKey: "user" },
  { value: "viewer", labelKey: "viewer" },
] as const satisfies readonly { value: string; labelKey: DevRoleLabelKey }[];

export function DevRoleToggle() {
  const t = useTranslations("app.devRoleToggle");
  const router = useRouter();
  const queryClient = useQueryClient();
  const { roles, isAuthenticated, isNoAuthMode, refreshPermissions } =
    useAuth();
  const { brand } = useBrand();
  const currentRole = DEV_ROLES.find((r) => roles.includes(r.value))?.value;

  const mutation = useMutation({
    mutationFn: async (role: string) => {
      const response = await apiClient.post<{ role?: string }>(
        "/users/me/dev-role",
        { role },
      );
      if (response.status < 200 || response.status >= 300) {
        const result = (response.data ?? {}) as Record<string, unknown>;
        throw new Error(
          parseApiError(result) ?? t("failed", { status: response.status }),
        );
      }
      return response.data;
    },
    onSuccess: async (data) => {
      await Promise.all([
        refreshPermissions(),
        queryClient.invalidateQueries(connectorsQueryFilter),
        queryClient.invalidateQueries({
          queryKey: CONNECTOR_USER_ACCESS_KEY,
        }),
      ]);
      router.refresh();
      const role = DEV_ROLES.find((r) => r.value === data.role);
      toast.success(
        t("switched", {
          role: role ? t(`roles.${role.labelKey}`) : (data.role ?? ""),
        }),
      );
    },
    onError: (error: Error) => {
      toast.error(error.message);
    },
  });

  if (
    !IBM_THEME_DEV ||
    brand === "oss" ||
    (!isAuthenticated && !isNoAuthMode)
  ) {
    return null;
  }

  return (
    <div
      className="flex items-center gap-0.5 border border-border rounded-full px-0.5"
      title={t("title")}
    >
      {DEV_ROLES.map((role) => (
        <button
          key={role.value}
          type="button"
          disabled={mutation.isPending}
          className={`px-2 h-6 rounded-full text-xxs font-medium transition-colors disabled:opacity-50 ${
            currentRole === role.value
              ? "bg-blue-600 text-white"
              : "text-foreground hover:bg-blue-600 hover:text-white"
          }`}
          onClick={() => mutation.mutate(role.value)}
          data-testid={`dev-role-${role.value}`}
        >
          {t(`roles.${role.labelKey}`)}
        </button>
      ))}
    </div>
  );
}
