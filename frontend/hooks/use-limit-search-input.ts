import { useTranslations } from "next-intl";
import { useCallback } from "react";
import { toast } from "sonner";
import { SUGGEST_MAX_CHARS } from "@/app/api/queries/useGetSearchSuggestions";

/**
 * Returns a function that clamps typed or pasted search text to the suggestion
 * length cap and tells the user when input was dropped. The fixed toast id
 * keeps held keys from stacking popups.
 *
 * A hook rather than a plain function because it shows translated text, and
 * only hooks and components can read translations.
 */
export function useLimitSearchInput(): (value: string) => string {
  const t = useTranslations("knowledge.search");
  return useCallback(
    (value: string) => {
      const characters = [...value];
      if (characters.length <= SUGGEST_MAX_CHARS) return value;
      toast.error(t("tooLong", { max: SUGGEST_MAX_CHARS }), {
        id: "search-query-limit",
      });
      return characters.slice(0, SUGGEST_MAX_CHARS).join("");
    },
    [t],
  );
}
