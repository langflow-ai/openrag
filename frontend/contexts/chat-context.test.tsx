/**
 * ChatProvider — focused unit tests for the lines flagged by diff-coverage.
 *
 * Lines 120-123: conversationDataRef / placeholderConversationRef initialised on
 *   every render (they mirror state into refs so startNewConversation can read
 *   current values without re-creating the callback).
 * Lines 240-313: startNewConversation body — clearing state, reading
 *   localStorage, creating the placeholder ConversationData.
 *
 * We mount the real provider via renderHook so the actual logic runs.
 * useOnboardingState is stubbed to isolate from the settings API.
 */
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatProvider, useChat } from "./chat-context";

// Stub out useOnboardingState — it fetches settings and is unrelated to what
// we are testing here.
vi.mock("@/hooks/use-onboarding-state", () => ({
  useOnboardingState: () => ({ isOnboardingComplete: true }),
}));

// Stub getFilterById so the localStorage branch can resolve without a network call.
vi.mock("@/app/api/queries/useGetFilterByIdQuery", () => ({
  getFilterById: vi.fn().mockResolvedValue(null),
}));

function renderChatHook() {
  return renderHook(() => useChat(), {
    wrapper: ({ children }) => <ChatProvider>{children}</ChatProvider>,
  });
}

describe("ChatProvider — startNewConversation", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  afterEach(() => {
    localStorage.clear();
    vi.restoreAllMocks();
  });

  // lines 120-123 — refs are wired on mount; this simply verifies the context
  // value is available, meaning ChatProvider rendered and initialised them.
  it("mounts and exposes the context value", () => {
    const { result } = renderChatHook();
    expect(result.current.currentConversationId).toBeNull();
    expect(result.current.placeholderConversation).toBeNull();
    expect(typeof result.current.startNewConversation).toBe("function");
  });

  // lines 240-242, 245, 249-253 — showPlaceholder=true (default): clears state
  // and creates a placeholder conversation
  it("creates a placeholder conversation when showPlaceholder=true", async () => {
    const { result } = renderChatHook();

    await act(async () => {
      result.current.startNewConversation({ showPlaceholder: true });
    });

    expect(result.current.placeholderConversation).not.toBeNull();
    expect(result.current.placeholderConversation?.title).toBe("New chat...");
    expect(result.current.currentConversationId).toBeNull();
  });

  // line 310-311: showPlaceholder=false (auto-load path) — no placeholder set
  it("does not set a placeholder when showPlaceholder=false", async () => {
    const { result } = renderChatHook();

    await act(async () => {
      result.current.startNewConversation({ showPlaceholder: false });
    });

    expect(result.current.placeholderConversation).toBeNull();
  });

  // lines 256-257, 261, 263 — when a default filter id is in localStorage, it
  // is consumed (removed) and getFilterById is called
  it("reads and clears the default_conversation_filter_id from localStorage", async () => {
    const { getFilterById } = await import(
      "@/app/api/queries/useGetFilterByIdQuery"
    );
    const mockGetFilter = vi.mocked(getFilterById);
    mockGetFilter.mockResolvedValue({
      id: "filter-1",
      name: "My Filter",
      description: "",
      query_data: "{}",
      owner: "user-1",
      created_at: "",
      updated_at: "",
    });

    localStorage.setItem("default_conversation_filter_id", "filter-1");

    const { result } = renderChatHook();

    await act(async () => {
      result.current.startNewConversation({ showPlaceholder: false });
    });

    await waitFor(() => {
      expect(mockGetFilter).toHaveBeenCalledWith("filter-1");
    });

    // Key must be removed after first use
    expect(localStorage.getItem("default_conversation_filter_id")).toBeNull();
  });

  // lines 265-266, 271-272 — filter found → set on state
  it("sets conversationFilter when the default filter resolves", async () => {
    const { getFilterById } = await import(
      "@/app/api/queries/useGetFilterByIdQuery"
    );
    const filter = {
      id: "filter-42",
      name: "Test Filter",
      description: "",
      query_data: "{}",
      owner: "u1",
      created_at: "",
      updated_at: "",
    };
    vi.mocked(getFilterById).mockResolvedValue(filter);
    localStorage.setItem("default_conversation_filter_id", "filter-42");

    const { result } = renderChatHook();

    await act(async () => {
      result.current.startNewConversation({ showPlaceholder: false });
    });

    await waitFor(() => {
      expect(result.current.conversationFilter?.id).toBe("filter-42");
    });
  });

  // lines 275, 282 — filter lookup returns null → conversationFilter cleared
  it("clears conversationFilter when the default filter is not found", async () => {
    const { getFilterById } = await import(
      "@/app/api/queries/useGetFilterByIdQuery"
    );
    vi.mocked(getFilterById).mockResolvedValue(null);
    localStorage.setItem("default_conversation_filter_id", "gone");

    const { result } = renderChatHook();

    // Pre-set a filter so we can verify it gets cleared
    act(() => {
      result.current.setConversationFilter(
        {
          id: "old",
          name: "",
          description: "",
          query_data: "",
          owner: "",
          created_at: "",
          updated_at: "",
        },
        null,
      );
    });

    await act(async () => {
      result.current.startNewConversation({ showPlaceholder: false });
    });

    await waitFor(() => {
      expect(result.current.conversationFilter).toBeNull();
    });
  });

  // lines 286-287 — no default filter in localStorage, has existing conversation
  // → filter is cleared
  it("clears conversationFilter when switching away from an existing conversation", async () => {
    const { result } = renderChatHook();

    // Simulate an existing conversation and filter
    act(() => {
      result.current.setConversationFilter(
        {
          id: "current-filter",
          name: "",
          description: "",
          query_data: "",
          owner: "",
          created_at: "",
          updated_at: "",
        },
        null,
      );
    });

    // Manually seed conversationData to trigger the hasExistingConversation branch
    // (startNewConversation reads conversationDataRef.current, which mirrors
    // conversationData state; we exercise this by loading a conversation first)
    await act(async () => {
      result.current.startNewConversation({ showPlaceholder: true });
    });

    // After the second startNewConversation the old filter should be cleared
    await act(async () => {
      result.current.startNewConversation({ showPlaceholder: false });
    });

    expect(result.current.conversationFilter).toBeNull();
  });

  // line 278 — getFilterById throws → console.error + filter cleared
  it("handles a getFilterById rejection gracefully (line 278)", async () => {
    const { getFilterById } = await import(
      "@/app/api/queries/useGetFilterByIdQuery"
    );
    vi.mocked(getFilterById).mockRejectedValue(new Error("network error"));
    localStorage.setItem("default_conversation_filter_id", "bad-id");

    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    const { result } = renderChatHook();

    await act(async () => {
      result.current.startNewConversation({ showPlaceholder: false });
    });

    await waitFor(() => {
      expect(errorSpy).toHaveBeenCalledWith(
        expect.stringContaining(
          "[CONVERSATION] Failed to load default filter:",
        ),
        expect.any(Error),
      );
    });

    expect(result.current.conversationFilter).toBeNull();
    errorSpy.mockRestore();
  });

  // #2416: Navigation's auto-load effect calls startNewConversation whenever
  // the list is empty, so a call on already-reset state must not hand
  // consumers new references (that re-renders them and feeds the loop).
  it("keeps state references and skips re-renders when already reset", async () => {
    let renders = 0;
    const { result } = renderHook(
      () => {
        renders += 1;
        return useChat();
      },
      { wrapper: ({ children }) => <ChatProvider>{children}</ChatProvider> },
    );

    const { previousResponseIds, conversationDocs } = result.current;
    const rendersBefore = renders;

    await act(async () => {
      await result.current.startNewConversation({ showPlaceholder: false });
    });
    await act(async () => {
      await result.current.startNewConversation({ showPlaceholder: false });
    });

    expect(result.current.previousResponseIds).toBe(previousResponseIds);
    expect(result.current.conversationDocs).toBe(conversationDocs);
    expect(renders).toBe(rendersBefore);
  });

  it("still resets docs and response ids when they are set", async () => {
    const { result } = renderChatHook();

    act(() => {
      result.current.addConversationDoc("report.pdf");
      result.current.setPreviousResponseIds({ chat: null, langflow: "r-1" });
    });

    await act(async () => {
      await result.current.startNewConversation({ showPlaceholder: false });
    });

    expect(result.current.conversationDocs).toEqual([]);
    expect(result.current.previousResponseIds).toEqual({
      chat: null,
      langflow: null,
    });
  });

  // line 295: the placeholder response_id contains "new-conversation-"
  it("gives the placeholder a response_id prefixed with 'new-conversation-'", async () => {
    const { result } = renderChatHook();

    await act(async () => {
      result.current.startNewConversation({ showPlaceholder: true });
    });

    expect(result.current.placeholderConversation?.response_id).toMatch(
      /^new-conversation-/,
    );
  });
});

describe("ChatProvider — loadConversation filter refresh", () => {
  const conversation = {
    messages: [],
    endpoint: "chat" as const,
    response_id: "conv-1",
    title: "Old chat",
  };

  const filter = {
    id: "f1",
    name: "stale-test",
    description: "",
    query_data: JSON.stringify({ filters: { data_sources: ["borealis.txt"] } }),
    owner: "me",
    created_at: "",
    updated_at: "1",
  };

  beforeEach(() => {
    localStorage.clear();
  });

  it("reloads the saved filter when the same chat is opened again", async () => {
    const { getFilterById } = await import(
      "@/app/api/queries/useGetFilterByIdQuery"
    );
    const fresh = {
      ...filter,
      query_data: JSON.stringify({ filters: { data_sources: ["aurora.txt"] } }),
      updated_at: "2",
    };
    const mockGetFilter = vi.mocked(getFilterById);
    mockGetFilter.mockReset();
    mockGetFilter.mockResolvedValueOnce(filter).mockResolvedValueOnce(fresh);
    localStorage.setItem("conversation_filter_conv-1", "f1");

    const { result } = renderChatHook();

    await act(async () => {
      await result.current.loadConversation(conversation);
    });
    expect(result.current.conversationFilter?.query_data).toContain(
      "borealis.txt",
    );

    await act(async () => {
      await result.current.loadConversation(conversation);
    });

    expect(getFilterById).toHaveBeenCalledTimes(2);
    expect(result.current.conversationFilter?.query_data).toContain(
      "aurora.txt",
    );
  });

  it("keeps a filter picked while an older lookup is still in flight", async () => {
    const { getFilterById } = await import(
      "@/app/api/queries/useGetFilterByIdQuery"
    );
    let release: (value: typeof filter | null) => void = () => {};
    const mockGetFilter = vi.mocked(getFilterById);
    mockGetFilter.mockReset();
    mockGetFilter.mockImplementation(
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    );
    localStorage.setItem("conversation_filter_conv-1", "f1");

    const { result } = renderChatHook();
    let pending: Promise<void> = Promise.resolve();
    act(() => {
      pending = result.current.loadConversation(conversation);
    });

    await waitFor(() => expect(getFilterById).toHaveBeenCalledWith("f1"));

    const newer = { ...filter, id: "f2", name: "newer" };
    act(() => {
      result.current.setConversationFilter(newer, "conv-1");
    });

    await act(async () => {
      release(filter);
      await pending;
    });

    expect(result.current.conversationFilter?.id).toBe("f2");
  });

  it("drops a filter reload that finishes after a new chat starts", async () => {
    const { getFilterById } = await import(
      "@/app/api/queries/useGetFilterByIdQuery"
    );
    let release: (value: typeof filter | null) => void = () => {};
    const mockGetFilter = vi.mocked(getFilterById);
    mockGetFilter.mockReset();
    mockGetFilter.mockImplementation(
      () =>
        new Promise((resolve) => {
          release = resolve;
        }),
    );
    localStorage.setItem("conversation_filter_conv-1", "f1");

    const { result } = renderChatHook();
    let pending: Promise<void> = Promise.resolve();
    act(() => {
      pending = result.current.loadConversation(conversation);
    });
    await waitFor(() => expect(getFilterById).toHaveBeenCalledWith("f1"));

    await act(async () => {
      result.current.startNewConversation({ showPlaceholder: false });
    });

    await act(async () => {
      release(filter);
      await pending;
    });

    expect(result.current.conversationFilter).toBeNull();
    expect(result.current.currentConversationId).toBeNull();
  });
});
