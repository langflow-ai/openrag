"use client";

import { Plus } from "lucide-react";
import { useGetAllFiltersQuery } from "@/app/api/queries/useGetAllFiltersQuery";
import type { KnowledgeFilter } from "@/app/api/queries/useGetFiltersSearchQuery";
import { useKnowledgeFilter } from "@/contexts/knowledge-filter-context";
import { useTask } from "@/contexts/task-context";
import {
  type FilterColor,
  type IconKey,
  iconKeyToComponent,
} from "@/lib/filter-constants";
import { isCollectionFilter } from "@/lib/filter-normalization";
import { cn } from "@/lib/utils";
import { filterAccentClasses } from "./knowledge-filter-panel";

interface ParsedQueryData {
  query: string;
  filters: {
    data_sources: string[];
    document_types: string[];
    owners: string[];
  };
  limit: number;
  scoreThreshold: number;
  color: FilterColor;
  icon: IconKey;
}

interface KnowledgeFilterListProps {
  selectedFilter: KnowledgeFilter | null;
  onFilterSelect: (filter: KnowledgeFilter | null) => void;
}

/**
 * The scope summary on a filter's row: its source limit, and whether it is
 * limited to the documents added to it (a collection filter).
 */
export function filterScopeBadge(
  queryData: string,
  activeSourceCount?: number,
): string {
  const filters = JSON.parse(queryData).filters ?? {};
  const dataSources: string[] = filters.data_sources ?? ["*"];
  const allSources = dataSources[0] === "*";
  const count = activeSourceCount ?? dataSources.length;
  const sources = `${count} ${count === 1 ? "source" : "sources"}`;
  if (isCollectionFilter(filters)) {
    return allSources ? "Collection" : `Collection · ${sources}`;
  }
  return allSources ? "All sources" : sources;
}

const parseQueryData = (queryData: string): ParsedQueryData => {
  const parsed = JSON.parse(queryData);
  return {
    query: parsed.query ?? "",
    filters: {
      data_sources: parsed.filters?.data_sources ?? ["*"],
      document_types: parsed.filters?.document_types ?? ["*"],
      owners: parsed.filters?.owners ?? ["*"],
    },
    limit: parsed.limit ?? 10,
    scoreThreshold: parsed.scoreThreshold ?? 0,
    color: parsed.color ?? "zinc",
    icon: parsed.icon ?? "filter",
  };
};

export function KnowledgeFilterList({
  selectedFilter,
  onFilterSelect,
}: KnowledgeFilterListProps) {
  const { startCreateMode } = useKnowledgeFilter();
  const { closeMenu } = useTask();

  const { data, isFetching: loading } = useGetAllFiltersQuery();

  const filters = data || [];

  const handleFilterSelect = (filter: KnowledgeFilter) => {
    if (filter.id === selectedFilter?.id) {
      onFilterSelect(null);
      return;
    }
    closeMenu();
    onFilterSelect(filter);
  };

  const handleCreateNew = () => {
    closeMenu();
    startCreateMode();
  };

  return (
    <div className="flex-1 min-h-0 flex flex-col">
      <div className="px-3 flex-1 min-h-0 flex flex-col">
        <div className="shrink-0">
          <div className="flex items-center justify-between mb-3 mr-2 ml-4">
            <h3 className="text-xs font-medium text-muted-foreground">
              Knowledge Filters
            </h3>
            <button
              type="button"
              className="p-1 hover:bg-accent rounded"
              onClick={handleCreateNew}
              title="Create New Filter"
            >
              <Plus className="h-4 w-4 text-muted-foreground" />
            </button>
          </div>
          <div className="overflow-y-auto scrollbar-hide space-y-1">
            {loading ? (
              <div className="text-mmd text-muted-foreground p-2 ml-2">
                Loading...
              </div>
            ) : filters.length === 0 ? (
              <div className="text-mmd text-muted-foreground pb-2 pt-3 ml-4">
                No saved filters
              </div>
            ) : (
              filters.map((filter) => (
                <div
                  key={filter.id}
                  onClick={() => handleFilterSelect(filter)}
                  className={cn(
                    "flex items-center gap-3 px-3 py-2 w-full rounded-lg hover:bg-accent hover:text-accent-foreground cursor-pointer group transition-colors",
                    selectedFilter?.id === filter.id &&
                      "active bg-accent text-accent-foreground",
                  )}
                >
                  <div className="flex flex-col gap-1 flex-1 min-w-0">
                    <div className="flex items-center gap-2">
                      {(() => {
                        const parsed = parseQueryData(
                          filter.query_data,
                        ) as ParsedQueryData;
                        const Icon = iconKeyToComponent(parsed.icon);
                        return (
                          <div
                            className={cn(
                              "flex items-center justify-center w-5 h-5 rounded transition-colors",
                              filterAccentClasses[parsed.color],
                              parsed.color === "zinc" &&
                                "group-hover:bg-background group-[.active]:bg-background",
                            )}
                          >
                            {Icon && <Icon className="h-3 w-3" />}
                          </div>
                        );
                      })()}
                      <div className="text-sm font-medium truncate group-hover:text-accent-foreground">
                        {filter.name}
                      </div>
                    </div>
                    {filter.description && (
                      <div className="text-xs text-muted-foreground line-clamp-2">
                        {filter.description}
                      </div>
                    )}
                    <div className="flex items-center gap-2">
                      <div className="text-xs text-muted-foreground">
                        {new Date(filter.created_at).toLocaleDateString(
                          undefined,
                          {
                            month: "short",
                            day: "numeric",
                            year: "numeric",
                          },
                        )}
                      </div>
                      <span className="text-xs bg-muted text-muted-foreground px-1 py-0.5 rounded-sm group-hover:bg-background group-[.active]:bg-background transition-colors">
                        {filterScopeBadge(
                          filter.query_data,
                          filter.active_source_count,
                        )}
                      </span>
                    </div>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
        {/* Create flow moved to panel create mode */}
      </div>
    </div>
  );
}
