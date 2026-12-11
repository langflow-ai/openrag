"use client";

import {
  createContext,
  type ReactNode,
  use,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useOnboardingState } from "@/hooks/use-onboarding-state";

export type EndpointType = "chat" | "langflow";

interface ConversationDocument {
  filename: string;
  uploadTime: Date;
}

interface ConversationMessage {
  role: string;
  content: string;
  timestamp?: string;
  response_id?: string;
}

interface KnowledgeFilter {
  id: string;
  name: string;
  description: string;
  query_data: string;
  owner: string;
  created_at: string;
  updated_at: string;
}

interface ConversationData {
  messages: ConversationMessage[];
  endpoint: EndpointType;
  response_id: string;
  title: string;
  filter?: KnowledgeFilter | null;
  [key: string]: unknown;
}

interface ChatContextType {
  endpoint: EndpointType;
  setEndpoint: (endpoint: EndpointType) => void;
  currentConversationId: string | null;
  setCurrentConversationId: (id: string | null) => void;
  previousResponseIds: {
    chat: string | null;
    langflow: string | null;
  };
  setPreviousResponseIds: (
    ids:
      | { chat: string | null; langflow: string | null }
      | ((prev: { chat: string | null; langflow: string | null }) => {
          chat: string | null;
          langflow: string | null;
        }),
  ) => void;
  refreshConversations: (force?: boolean) => void;
  refreshConversationsSilent: () => Promise<void>;
  refreshTrigger: number;
  refreshTriggerSilent: number;
  loadConversation: (conversation: ConversationData) => Promise<void>;
  startNewConversation: (opts?: { showPlaceholder?: boolean }) => void;
  conversationData: ConversationData | null;
  forkFromResponse: (responseId: string) => void;
  conversationDocs: ConversationDocument[];
  addConversationDoc: (filename: string) => void;
  clearConversationDocs: () => void;
  placeholderConversation: ConversationData | null;
  setPlaceholderConversation: (conversation: ConversationData | null) => void;
  conversationLoaded: boolean;
  setConversationLoaded: (loaded: boolean) => void;
  conversationFilter: KnowledgeFilter | null;
  // responseId: undefined = use currentConversationId, null = don't save to localStorage
  setConversationFilter: (
    filter: KnowledgeFilter | null,
    responseId?: string | null,
  ) => void;
  hasChatError: boolean;
  setChatError: (hasError: boolean) => void;
  isOnboardingComplete: boolean;
  setOnboardingComplete: (complete: boolean) => void;
  loading: boolean;
  setLoading: (loading: boolean) => void;
}

const ChatContext = createContext<ChatContextType | undefined>(undefined);

interface ChatProviderProps {
  children: ReactNode;
}

export function ChatProvider({ children }: ChatProviderProps) {
  const [endpoint, setEndpoint] = useState<EndpointType>("langflow");
  const [currentConversationId, setCurrentConversationId] = useState<
    string | null
  >(null);
  const [previousResponseIds, setPreviousResponseIds] = useState<{
    chat: string | null;
    langflow: string | null;
  }>({ chat: null, langflow: null });
  const [refreshTrigger, setRefreshTrigger] = useState(0);
  const [refreshTriggerSilent, setRefreshTriggerSilent] = useState(0);
  const [conversationData, setConversationData] =
    useState<ConversationData | null>(null);
  const [conversationDocs, setConversationDocs] = useState<
    ConversationDocument[]
  >([]);
  const [placeholderConversation, setPlaceholderConversation] =
    useState<ConversationData | null>(null);
  // Refs so startNewConversation can read current values without re-creating
  // the callback every time conversationData or placeholderConversation changes.
  const conversationDataRef = useRef<ConversationData | null>(null);
  conversationDataRef.current = conversationData;
  const loadTokenRef = useRef(0);
  const placeholderConversationRef = useRef<ConversationData | null>(null);
  placeholderConversationRef.current = placeholderConversation;
  const [conversationLoaded, setConversationLoaded] = useState(false);
  const [conversationFilter, setConversationFilterState] =
    useState<KnowledgeFilter | null>(null);
  const [hasChatError, setChatError] = useState(false);
  const [loading, setLoading] = useState(false);

  const { isOnboardingComplete } = useOnboardingState();

  const setOnboardingComplete = useCallback((_complete: boolean) => {
    // no-op: onboarding completion is now derived from settings via useOnboardingState
  }, []);

  // Listen for ingestion failures and set chat error flag
  useEffect(() => {
    const handleIngestionFailed = () => {
      setChatError(true);
    };

    window.addEventListener("ingestionFailed", handleIngestionFailed);
    return () => {
      window.removeEventListener("ingestionFailed", handleIngestionFailed);
    };
  }, []);

  // Debounce refresh requests to prevent excessive reloads
  const refreshTimeoutRef = useRef<NodeJS.Timeout | null>(null);

  const refreshConversations = useCallback((force = false) => {
    if (force) {
      // Immediate refresh for important updates like new conversations
      setRefreshTrigger((prev) => prev + 1);
      return;
    }

    // Clear any existing timeout
    if (refreshTimeoutRef.current) {
      clearTimeout(refreshTimeoutRef.current);
    }

    // Set a new timeout to debounce multiple rapid refresh calls
    refreshTimeoutRef.current = setTimeout(() => {
      setRefreshTrigger((prev) => prev + 1);
    }, 250); // 250ms debounce
  }, []);

  // Cleanup timeout on unmount
  useEffect(() => {
    return () => {
      if (refreshTimeoutRef.current) {
        clearTimeout(refreshTimeoutRef.current);
      }
    };
  }, []);

  // Silent refresh - updates data without loading states
  const refreshConversationsSilent = useCallback(async () => {
    // Trigger silent refresh that updates conversation data without showing loading states
    setRefreshTriggerSilent((prev) => prev + 1);
  }, []);

  const loadConversation = useCallback(
    async (conversation: ConversationData) => {
      const loadToken = ++loadTokenRef.current;
      setCurrentConversationId(conversation.response_id);
      setEndpoint(conversation.endpoint);
      // Store the full conversation data for the chat page to use
      setConversationData(conversation);

      // Reload the saved filter even when this chat is already open. The
      // in-memory copy is from when it was picked and misses later edits.
      const isDifferentConversation =
        conversation.response_id !== conversationData?.response_id;

      if (typeof window !== "undefined") {
        const filterKey = `conversation_filter_${conversation.response_id}`;
        const savedFilterId = localStorage.getItem(filterKey);

        if (savedFilterId) {
          // Import getFilterById dynamically to avoid circular dependency
          const { getFilterById } = await import(
            "@/app/api/queries/useGetFilterByIdQuery"
          );
          try {
            const filter = await getFilterById(savedFilterId);
            // A newer load, or a filter picked while this request was in
            // flight, wins over this result.
            if (loadToken !== loadTokenRef.current) return;
            if (filter && localStorage.getItem(filterKey) === savedFilterId) {
              setConversationFilterState((prev) => {
                if (
                  prev?.id === filter.id &&
                  prev.query_data === filter.query_data &&
                  prev.name === filter.name
                ) {
                  return prev;
                }
                return filter;
              });
              setConversationData((prev) => {
                if (!prev || prev.response_id !== conversation.response_id) {
                  return prev;
                }
                return { ...prev, filter };
              });
            }
          } catch (error) {
            console.error("[CONVERSATION] Failed to load filter:", error);
            if (loadToken !== loadTokenRef.current) return;
            if (isDifferentConversation) {
              localStorage.removeItem(filterKey);
              setConversationFilterState(null);
            }
          }
        } else if (isDifferentConversation) {
          setConversationFilterState(null);
        }
      }

      if (loadToken !== loadTokenRef.current) return;

      // Clear placeholder when loading a real conversation
      setPlaceholderConversation(null);
      setConversationLoaded(true);
      // Clear conversation docs to prevent duplicates when switching conversations
      setConversationDocs([]);
    },
    [conversationData?.response_id],
  );

  const startNewConversation = useCallback(
    async (opts?: { showPlaceholder?: boolean }) => {
      const showPlaceholder = opts?.showPlaceholder ?? true;
      // Drop a filter reload still in flight for the chat being left.
      loadTokenRef.current += 1;
      // Read current values via refs so this callback doesn't need them as deps.
      const hasExistingConversation =
        conversationDataRef.current !== null ||
        placeholderConversationRef.current !== null;

      // Clear current conversation data and reset state. Keep the previous
      // object/array when it is already reset so repeat calls don't hand
      // context consumers new references and re-render them (#2416).
      setCurrentConversationId(null);
      setPreviousResponseIds((prev) =>
        prev.chat === null && prev.langflow === null
          ? prev
          : { chat: null, langflow: null },
      );
      setConversationData(null);
      setConversationDocs((prev) => (prev.length === 0 ? prev : []));
      setConversationLoaded(false);

      // Load default filter if available (and clear it after first use)
      if (typeof window !== "undefined") {
        const defaultFilterId = localStorage.getItem(
          "default_conversation_filter_id",
        );

        if (defaultFilterId) {
          // Clear the default filter now so it's only used once
          localStorage.removeItem("default_conversation_filter_id");

          try {
            const { getFilterById } = await import(
              "@/app/api/queries/useGetFilterByIdQuery"
            );
            const filter = await getFilterById(defaultFilterId);

            if (filter) {
              setConversationFilterState(filter);
            } else {
              // Default filter was deleted
              setConversationFilterState(null);
            }
          } catch (error) {
            console.error(
              "[CONVERSATION] Failed to load default filter:",
              error,
            );
            setConversationFilterState(null);
          }
        } else {
          // No default filter in localStorage
          if (hasExistingConversation) {
            setConversationFilterState(null);
          } else {
            // Don't clear the filter - it may have been set by storeDefaultFilterForNewConversations
          }
        }
      }

      // Create a temporary placeholder conversation to show in sidebar
      const newPlaceholderConversation: ConversationData = {
        response_id: "new-conversation-" + Date.now(),
        title: "New chat...",
        endpoint: endpoint,
        messages: [
          {
            role: "assistant",
            content: "How can I assist?",
            timestamp: new Date().toISOString(),
          },
        ],
        created_at: new Date().toISOString(),
        last_activity: new Date().toISOString(),
      };

      if (showPlaceholder) {
        setPlaceholderConversation(newPlaceholderConversation);
        // Force refresh so the sidebar shows the new placeholder immediately
        refreshConversations(true);
      }
      // When showPlaceholder=false (auto-load) we do NOT refresh — the caller
      // already has fresh conversation data and calling refreshConversations here
      // would mutate the query key, re-trigger this effect, and cause an infinite loop.
    },
    [endpoint, refreshConversations],
  );

  const addConversationDoc = useCallback((filename: string) => {
    setConversationDocs((prev) => [
      ...prev,
      { filename, uploadTime: new Date() },
    ]);
  }, []);

  const clearConversationDocs = useCallback(() => {
    setConversationDocs([]);
  }, []);

  const forkFromResponse = useCallback(
    (responseId: string) => {
      // Start a new conversation with the messages up to the fork point
      setCurrentConversationId(null); // Clear current conversation to indicate new conversation
      setConversationData(null); // Clear conversation data to prevent reloading
      // Set the response ID that we're forking from as the previous response ID
      setPreviousResponseIds((prev) => ({
        ...prev,
        [endpoint]: responseId,
      }));
      // Clear placeholder when forking
      setPlaceholderConversation(null);
      // The messages are already set by the chat page component before calling this
    },
    [endpoint],
  );

  const setConversationFilter = useCallback(
    (filter: KnowledgeFilter | null, responseId?: string | null) => {
      setConversationFilterState(filter);
      // Update the conversation data to include the filter
      setConversationData((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          filter,
        };
      });

      // Determine which conversation ID to use for saving
      // - undefined: use currentConversationId (default behavior)
      // - null: explicitly skip saving to localStorage
      // - string: use the provided responseId
      const targetId =
        responseId === undefined ? currentConversationId : responseId;

      // Save filter association for the target conversation
      if (typeof window !== "undefined" && targetId) {
        const key = `conversation_filter_${targetId}`;
        if (filter) {
          localStorage.setItem(key, filter.id);
        } else {
          localStorage.removeItem(key);
        }
      }
    },
    [currentConversationId],
  );

  const value = useMemo<ChatContextType>(
    () => ({
      endpoint,
      setEndpoint,
      currentConversationId,
      setCurrentConversationId,
      previousResponseIds,
      setPreviousResponseIds,
      refreshConversations,
      refreshConversationsSilent,
      refreshTrigger,
      refreshTriggerSilent,
      loadConversation,
      startNewConversation,
      conversationData,
      forkFromResponse,
      conversationDocs,
      addConversationDoc,
      clearConversationDocs,
      placeholderConversation,
      setPlaceholderConversation,
      conversationLoaded,
      setConversationLoaded,
      conversationFilter,
      setConversationFilter,
      hasChatError,
      setChatError,
      isOnboardingComplete,
      setOnboardingComplete,
      loading,
      setLoading,
    }),
    [
      endpoint,
      currentConversationId,
      previousResponseIds,
      refreshConversations,
      refreshConversationsSilent,
      refreshTrigger,
      refreshTriggerSilent,
      loadConversation,
      startNewConversation,
      conversationData,
      forkFromResponse,
      conversationDocs,
      addConversationDoc,
      clearConversationDocs,
      placeholderConversation,
      conversationLoaded,
      conversationFilter,
      setConversationFilter,
      hasChatError,
      isOnboardingComplete,
      setOnboardingComplete,
      loading,
    ],
  );

  return <ChatContext.Provider value={value}>{children}</ChatContext.Provider>;
}

export function useChat(): ChatContextType {
  const context = use(ChatContext);
  if (context === undefined) {
    throw new Error("useChat must be used within a ChatProvider");
  }
  return context;
}
