/** Knowledge date-range filter gate (mirrors the ingest-preview run-mode gate). */

import { IBM_THEME_DEV } from "@/lib/brand";

/**
 * Run modes that always show the date-range filter. SaaS is deliberately not
 * here: it is flag-gated below so existing SaaS deployments stay unchanged.
 * Any mode in neither set (on-prem, unknown) never shows it.
 */
const DATE_RANGE_FILTER_RUN_MODES = new Set(["oss"]);

/**
 * Run modes that show the date-range filter only when the backend reports
 * `date_range_v2: true` (opt-in via `OPENRAG_DATE_RANGE_V2_ENABLED`).
 */
const DATE_RANGE_FILTER_FLAG_GATED_RUN_MODES = new Set(["saas"]);

/**
 * Client-side gate for showing the date-range filter. OSS always shows it;
 * SaaS shows it only when `options.dateRangeV2` is true; every other mode,
 * including null, empty and unknown, hides it. Pass `isCloudBrand` so the
 * local IBM theme switch hides it the same way real `OPENRAG_RUN_MODE=saas`
 * would.
 *
 * This gate controls date-picker visibility only.
 * Saved date bounds still apply to search and chat when controls are hidden.
 */
export function isDateRangeFilterEnabled(
  runMode: string | null | undefined,
  options?: { isCloudBrand?: boolean; dateRangeV2?: boolean | null },
): boolean {
  if (runMode == null) return false;
  if (IBM_THEME_DEV && options?.isCloudBrand) return false;
  if (DATE_RANGE_FILTER_RUN_MODES.has(runMode)) return true;
  return (
    DATE_RANGE_FILTER_FLAG_GATED_RUN_MODES.has(runMode) &&
    options?.dateRangeV2 === true
  );
}

/**
 * Gate for the date range v2 experience. True only when the base date-range
 * filter gate passes AND the backend explicitly reported `date_range_v2: true`.
 * Missing, null and undefined flags (older backends) are all false.
 */
export function isDateRangeV2Enabled(
  runMode: string | null | undefined,
  v2Flag: boolean | null | undefined,
  options?: { isCloudBrand?: boolean },
): boolean {
  return (
    isDateRangeFilterEnabled(runMode, { ...options, dateRangeV2: v2Flag }) &&
    v2Flag === true
  );
}
