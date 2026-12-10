import { ArrowRight, Search, X } from "lucide-react";
import { useRouter } from "next/navigation";
import { type ChangeEvent, type FormEvent, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useKnowledgeFilter } from "@/contexts/knowledge-filter-context";
import { useLimitSearchInput } from "@/hooks/use-limit-search-input";
import { trackButton } from "@/lib/analytics";
import { buildChunksUrl } from "@/lib/chunks-url";
import type { FilterInput } from "@/lib/filter-normalization";
import { cn } from "@/lib/utils";
import { filterAccentClasses } from "./knowledge-filter-panel";
import {
  SearchSuggestionsPopover,
  useSearchSuggestionsBox,
} from "./search-suggestions";

export type KnowledgeSearchInputProps = {
  /** Controlled value — when set with onSearch, skips global queryOverride. */
  value?: string;
  onSearch?: (query: string) => void;
  onClear?: () => void;
  placeholder?: string;
  /** Hide the selected-filter chip (file-scoped panels). */
  hideFilterChip?: boolean;
  /** Hide the submit arrow (live-filter / header search). */
  hideSubmit?: boolean;
  className?: string;
  inputClassName?: string;
};

function trackSearch(queryLength: number, hasFilter: boolean) {
  trackButton({
    CTA: "Search Knowledge",
    elementId: "search-knowledge-button",
    namespace: "knowledge",
    payload: { queryLength, hasFilter },
  });
}

export function KnowledgeSearchInput({
  value,
  onSearch,
  onClear,
  placeholder,
  hideFilterChip = false,
  hideSubmit = false,
  className,
  inputClassName,
}: KnowledgeSearchInputProps = {}) {
  const controlled = onSearch != null;
  const router = useRouter();
  const limitSearchInput = useLimitSearchInput();
  const {
    selectedFilter,
    setSelectedFilter,
    parsedFilterData,
    queryOverride,
    setQueryOverride,
    effectiveDateRange,
  } = useKnowledgeFilter();

  // Suggestions cover the same documents as the table: the selected filter's
  // scope with the effective date range, which is the toolbar's range when one
  // is set (it can also clear the filter's saved range), else the filter's own.
  const suggestionFilters = useMemo<FilterInput>(
    () => ({
      ...parsedFilterData?.filters,
      created_after: effectiveDateRange.createdAfter,
      created_before: effectiveDateRange.createdBefore,
    }),
    [parsedFilterData?.filters, effectiveDateRange],
  );

  // Uncontrolled (knowledge page): draft until submit; sync when override changes.
  const [draft, setDraft] = useState(queryOverride || "");
  const [prevOverride, setPrevOverride] = useState(queryOverride);
  if (!controlled && queryOverride !== prevOverride) {
    setPrevOverride(queryOverride);
    setDraft(queryOverride || "");
  }

  const inputValue = controlled ? (value ?? "") : draft;

  const commitSearch = (raw: string) => {
    const next = raw.trim();
    trackSearch(next.length, Boolean(selectedFilter));
    if (controlled) {
      onSearch(next);
    } else {
      setQueryOverride(next);
    }
  };

  // Suggestions are for the knowledge page's commit-on-submit search. Controlled
  // inputs (file-scoped panels) already filter live as you type.
  const suggestions = useSearchSuggestionsBox({
    query: inputValue,
    filters: suggestionFilters,
    filterId: parsedFilterData?.filterId,
    scoreThreshold: parsedFilterData?.scoreThreshold,
    enabled: !controlled,
    onPickSuggestion: (text) => {
      setDraft(text);
      commitSearch(text);
    },
    onPickFile: (filename) => router.push(buildChunksUrl(filename, inputValue)),
  });

  const handleSubmit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    suggestions.dismiss();
    commitSearch(inputValue);
  };

  const handleClear = () => {
    if (controlled) {
      onClear?.();
      onSearch("");
    } else {
      setDraft("");
      setQueryOverride("");
    }
  };

  const showClear = Boolean(inputValue);

  return (
    <form
      className={cn(
        "flex flex-1 max-w-[min(640px,100%)] min-w-[100px]",
        className,
      )}
      onSubmit={handleSubmit}
    >
      <SearchSuggestionsPopover box={suggestions} query={inputValue}>
        <div
          {...suggestions.anchorProps}
          className={cn(
            "primary-input group/input min-h-10 flex! w-full items-center flex-nowrap focus-within:border-foreground transition-colors p-[0.3rem]!",
            inputClassName,
          )}
        >
          {!hideFilterChip && selectedFilter?.name && (
            <div
              title={selectedFilter.name}
              className={`flex items-center gap-1 h-full px-1.5 py-0.5 mr-1 rounded max-w-[25%] ${
                filterAccentClasses[parsedFilterData?.color || "zinc"]
              }`}
            >
              <span className="truncate text-xs font-medium">
                {selectedFilter.name}
              </span>
              <X
                aria-label="Remove filter"
                className="h-4 w-4 shrink-0 cursor-pointer"
                onClick={() => setSelectedFilter(null)}
              />
            </div>
          )}
          <Search
            className="h-4 w-4 ml-1 shrink-0 text-placeholder-foreground"
            strokeWidth={1.5}
          />
          <input
            {...(controlled ? {} : suggestions.inputProps)}
            className="bg-transparent w-full h-full ml-2 focus:outline-hidden focus-visible:outline-hidden font-mono placeholder:font-mono"
            name="search-query"
            id="search-query"
            type="text"
            placeholder={placeholder ?? "Search your documents..."}
            value={inputValue}
            onChange={(e: ChangeEvent<HTMLInputElement>) => {
              const next = e.target.value;
              if (controlled) {
                // File-scoped panels filter as you type / paste.
                onSearch(next);
              } else {
                setDraft(limitSearchInput(next));
              }
            }}
          />
          {showClear && (
            <Button
              variant="ghost"
              className="h-full rounded-sm px-1.5! py-0!"
              type="button"
              aria-label="Clear search"
              onClick={handleClear}
            >
              <X className="h-4 w-4" />
            </Button>
          )}
          {!hideSubmit && (
            <Button
              variant="ghost"
              className={cn(
                "h-full rounded-sm px-1.5! py-0! hidden group-focus-within/input:block",
                inputValue && "block",
              )}
              type="submit"
            >
              <ArrowRight className="h-4 w-4" />
            </Button>
          )}
        </div>
      </SearchSuggestionsPopover>
    </form>
  );
}
