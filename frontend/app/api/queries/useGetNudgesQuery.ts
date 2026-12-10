import {
  type UseQueryOptions,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useChat } from "@/contexts/chat-context";
import { apiClient, isRequestCancelled } from "@/lib/api-client";
import { useProviderHealthQuery } from "./useProviderHealthQuery";

type Nudge = string;

const DEFAULT_NUDGES: Nudge[] = [];

export interface NudgeFilters {
  data_sources?: string[];
  document_types?: string[];
  owners?: string[];
}

export interface NudgeQueryParams {
  chatId?: string | null;
  filters?: NudgeFilters;
  limit?: number;
  scoreThreshold?: number;
  /** Saved filter whose full scope (including collection membership) the server applies. */
  filterId?: string;
}

export const useGetNudgesQuery = (
  params: NudgeQueryParams | null = {},
  options?: Omit<
    UseQueryOptions<Nudge[], Error, Nudge[]>,
    "queryKey" | "queryFn"
  >,
) => {
  const { chatId, filters, limit, scoreThreshold, filterId } = params ?? {};
  const queryClient = useQueryClient();
  const { isOnboardingComplete } = useChat();

  // Check if LLM provider is healthy
  // If health data is not available yet, assume healthy (optimistic)
  // Only disable if health data exists and shows LLM error
  const { data: health } = useProviderHealthQuery();
  const isLLMHealthy =
    health === undefined ||
    (health?.status === "healthy" && !health?.llm_error);

  function cancel() {
    queryClient.removeQueries({
      queryKey: ["nudges", chatId, filters, limit, scoreThreshold, filterId],
    });
  }

  /** Fetches nudges for the given chat; silently returns the default list on cancellation or error. */
  async function getNudges(context: {
    signal?: AbortSignal;
  }): Promise<Nudge[]> {
    try {
      const requestBody: {
        filters?: NudgeFilters;
        limit?: number;
        score_threshold?: number;
        filter_id?: string;
      } = {};

      if (filters) {
        requestBody.filters = filters;
      }
      if (limit !== undefined) {
        requestBody.limit = limit;
      }
      if (filterId) {
        requestBody.filter_id = filterId;
      }
      if (scoreThreshold !== undefined) {
        requestBody.score_threshold = scoreThreshold;
      }

      const response = await apiClient.post(
        `/nudges${chatId ? `/${chatId}` : ""}`,
        requestBody,
        { signal: context.signal },
      );
      const data = response.data;

      if (data.response && typeof data.response === "string") {
        return data.response.split("\n").filter(Boolean);
      }

      return DEFAULT_NUDGES;
    } catch (error) {
      // Ignore abort errors - these are expected when requests are cancelled
      if (isRequestCancelled(error)) {
        return DEFAULT_NUDGES;
      }
      console.error("Error getting nudges", error);
      return DEFAULT_NUDGES;
    }
  }

  // Extract enabled from options and combine with onboarding completion and LLM health checks
  // Query is only enabled if onboarding is complete AND LLM provider is healthy AND the caller's enabled condition is met
  const callerEnabled = options?.enabled ?? true;
  const enabled = isOnboardingComplete && isLLMHealthy && callerEnabled;

  const { data, isLoading, isError, error, refetch, isFetching } = useQuery(
    {
      queryKey: ["nudges", chatId, filters, limit, scoreThreshold, filterId],
      queryFn: getNudges,
      staleTime: 10000, // Consider data fresh for 10 seconds to prevent rapid refetching
      networkMode: "always", // Ensure requests can be cancelled
      refetchOnMount: false, // Don't refetch on every mount
      refetchOnWindowFocus: false, // Don't refetch when window regains focus
      refetchInterval: (query) => {
        // If data is empty, refetch every 5 seconds
        const data = query.state.data;
        return Array.isArray(data) && data.length === 0 ? 5000 : false;
      },
      ...options,
      enabled, // Override enabled after spreading options to ensure onboarding check is applied
    },
    queryClient,
  );

  return { data, isLoading, isError, error, refetch, isFetching, cancel };
};
