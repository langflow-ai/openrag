"use client";

import { CheckIcon, ChevronsUpDownIcon } from "lucide-react";
import { useTranslations } from "next-intl";
import { useDeferredValue, useId, useMemo, useState } from "react";
import { useGetModelProvidersQuery } from "@/app/api/queries/useGetModelProvidersQuery";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Command,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { cn } from "@/lib/utils";
import { CapabilityStrip } from "./capability-strip";
import { MODELS_PER_PROVIDER } from "./model-info";
import type {
  GroupedModelOption,
  ModelOption,
  ModelSelectorProps,
} from "./types";

// Re-exported so existing `from "@/components/models/model-selector"` imports
// keep working; the definitions themselves live in `./types` now.
export type {
  GroupedModelOption,
  ModelOption,
  ModelSelectorProps,
} from "./types";

function optionProvider(
  option: ModelOption,
  group?: GroupedModelOption,
): string | undefined {
  return option.provider ?? group?.provider;
}

/** How close a retirement has to be before the model drops out of the list. */
const RETIRING_SOON_DAYS = 90;

/**
 * A model close enough to retirement to be worth hiding by default.
 *
 * Not simply "has a deprecation_date": providers use that field very
 * differently. Anthropic stamps one on *every* model at launch, roughly a year
 * out, so hiding on presence alone would leave 2 of its 17 models on screen.
 * OpenAI leaves current models undated and sunsets a whole legacy generation
 * on one shared date. A window reads correctly for both — it hides OpenAI's
 * gpt-3.5 family and Anthropic's 4-5 generation, and nothing at all for
 * providers that publish no dates.
 *
 * The backend already drops models whose date has passed, so anything here is
 * still callable — hidden, never taken away.
 */
function isRetiringSoon(option: ModelOption): boolean {
  const date = option.model?.deprecation_date;
  if (!date) return false;
  const retires = Date.parse(date);
  if (Number.isNaN(retires)) return false;
  return retires <= Date.now() + RETIRING_SOON_DAYS * 86_400_000;
}

function isSelectedRow(
  option: ModelOption,
  value: string,
  selectedProvider?: string,
  group?: GroupedModelOption,
): boolean {
  if (option.value !== value) {
    return false;
  }
  if (!selectedProvider) {
    return true;
  }
  const provider = optionProvider(option, group);
  return !provider || provider === selectedProvider;
}

export function ModelSelector({
  options,
  groupedOptions,
  value = "",
  selectedProvider,
  onValueChange,
  icon,
  placeholder: providedPlaceholder,
  searchPlaceholder,
  previewLimit,
  noOptionsPlaceholder: providedEmpty,
  custom = false,
  hasError = false,
  defaultOpen = false,
  className,
  disabled,
  variant = "outline",
  ...props
}: ModelSelectorProps) {
  const t = useTranslations("models");
  const placeholder = providedPlaceholder ?? t("select");
  const noOptionsPlaceholder = providedEmpty ?? t("empty");
  // Badges come from `config/model_providers.yaml` via the providers API, so a
  // provider that declares one gets it in the picker heading without a
  // frontend change — the same list Settings and Onboarding already read.
  const { data: modelProviders } = useGetModelProvidersQuery();
  const providerBadges = useMemo(() => {
    const badges: Record<string, string> = {};
    for (const provider of modelProviders?.providers ?? []) {
      if (provider.badge) {
        badges[provider.name] = provider.badge;
      }
    }
    return badges;
  }, [modelProviders]);

  const [open, setOpen] = useState(defaultOpen);
  const [prevDefaultOpen, setPrevDefaultOpen] = useState(defaultOpen);
  if (defaultOpen !== prevDefaultOpen) {
    setPrevDefaultOpen(defaultOpen);
    if (defaultOpen) {
      setOpen(true);
    }
  }

  // A selector that accepts a typed model has to say so: the box is the only
  // way to reach a deployment name the catalogue cannot know. Selectors that
  // only pick from a fixed list (the watsonx endpoint picker) keep the plain
  // label, and any caller passing its own copy still wins.
  const searchBoxPlaceholder =
    searchPlaceholder ?? (custom ? t("customSearch") : t("search"));

  const [searchValue, setSearchValue] = useState("");
  const [showAllFlatOptions, setShowAllFlatOptions] = useState(false);
  // The option filter runs on the trimmed, lowercased search text, so the
  // custom entry has to use the trimmed text too — otherwise typing trailing
  // whitespace both defeats the duplicate check and stores a model id with
  // whitespace in it.
  const customValue = searchValue.trim();
  const deferredSearch = useDeferredValue(customValue.toLowerCase());
  const listboxId = useId();
  // Groups the user chose to expand past MODELS_PER_PROVIDER.
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(
    () => new Set(),
  );
  const toggleGroup = (group: string) =>
    setExpandedGroups((previous) => {
      const next = new Set(previous);
      if (!next.delete(group)) next.add(group);
      return next;
    });
  // Groups the user chose to see retiring models in.
  const [deprecatedGroups, setDeprecatedGroups] = useState<Set<string>>(
    () => new Set(),
  );
  const toggleDeprecated = (group: string) =>
    setDeprecatedGroups((previous) => {
      const next = new Set(previous);
      if (!next.delete(group)) next.add(group);
      return next;
    });

  // Flatten grouped options or use regular options. Memoized so the effect
  // below (which depends on allOptions) doesn't re-run on every render.
  const allOptions = useMemo(
    () => groupedOptions?.flatMap((group) => group.options) || options || [],
    [groupedOptions, options],
  );
  const allowCustomEntry = !!custom;

  const selectedOptionGroup = groupedOptions?.find((group) =>
    selectedProvider
      ? group.provider === selectedProvider
      : group.options.some((opt) => opt.value === value),
  );
  const selectedOption = allOptions.find((option) =>
    isSelectedRow(option, value, selectedProvider, selectedOptionGroup),
  );
  const selectedIcon =
    selectedOption?.icon || selectedOptionGroup?.icon || icon;

  const visibleGroups = useMemo(() => {
    if (!groupedOptions) return undefined;
    const matched = groupedOptions.flatMap((group) => {
      const providerMatches = group.group
        .toLowerCase()
        .includes(deferredSearch);
      const searched = deferredSearch
        ? group.options.filter(
            (option) =>
              providerMatches ||
              option.label.toLowerCase().includes(deferredSearch),
          )
        : group.options;
      // Retiring models are hidden until asked for, but never the one already
      // selected — taking the current choice off the list would make the
      // selector look broken to whoever set it.
      const deprecatedCount = searched.filter(isRetiringSoon).length;
      const matches = deprecatedGroups.has(group.group)
        ? searched
        : searched.filter(
            (option) =>
              !isRetiringSoon(option) ||
              isSelectedRow(option, value, selectedProvider, group),
          );
      // A custom name still needs one action per configured provider. Keeping
      // otherwise-empty groups visible makes provider selection deterministic
      // instead of falling back to a single provider-less row whenever the
      // typed name has no catalogue match.
      if (
        deferredSearch &&
        matches.length === 0 &&
        deprecatedCount === 0 &&
        (!allowCustomEntry || group.allowCustom === false)
      ) {
        return [];
      }
      // Collapsed groups show a preview; the trailing row expands them. The cap
      // applies while searching too, so without that row a search would drop
      // matches with nothing on screen to say so.
      const options = expandedGroups.has(group.group)
        ? matches
        : matches.slice(0, MODELS_PER_PROVIDER);
      return [
        { ...group, options, matchCount: matches.length, deprecatedCount },
      ];
    });
    return matched.slice(0, 40);
  }, [
    deferredSearch,
    groupedOptions,
    expandedGroups,
    deprecatedGroups,
    value,
    selectedProvider,
    allowCustomEntry,
  ]);
  const visibleOptions = useMemo(() => {
    if (groupedOptions) return [];
    const source = options ?? [];
    if (!deferredSearch) {
      if (previewLimit !== undefined) {
        return showAllFlatOptions ? source : source.slice(0, previewLimit);
      }
      return source.slice(0, 40);
    }
    const matches = source.filter((option) =>
      option.label.toLowerCase().includes(deferredSearch),
    );
    return previewLimit !== undefined ? matches : matches.slice(0, 100);
  }, [
    deferredSearch,
    groupedOptions,
    options,
    previewLimit,
    showAllFlatOptions,
  ]);
  const showFlatPreviewHint =
    previewLimit !== undefined &&
    !groupedOptions &&
    !deferredSearch &&
    !showAllFlatOptions &&
    (options?.length ?? 0) > previewLimit;

  // `shouldFilter={false}` means cmdk's own item count no longer reflects the
  // manual filtering above, so `CommandEmpty` cannot be trusted to appear.
  // Decide the empty state from the collections that actually render.
  const showCustomEntry = allowCustomEntry && !!customValue;
  // Grouped custom rows live inside a group, so a search that filters every
  // group away also takes the custom entry with it. Offer it on its own so a
  // model that is not in the catalogue can still be typed.
  // The fallback saves under selectedProvider, so it must respect that
  // provider's group opting out of custom names, and it has no provider to
  // fall back to when every group opts out.
  const selectedGroupBlocksCustom = !!groupedOptions?.some(
    (group) =>
      group.allowCustom === false &&
      (group.provider ?? group.options[0]?.provider) === selectedProvider,
  );
  const everyGroupBlocksCustom =
    !!groupedOptions?.length &&
    groupedOptions.every((group) => group.allowCustom === false);
  const showUngroupedCustomEntry =
    showCustomEntry &&
    !!groupedOptions &&
    (visibleGroups?.length ?? 0) === 0 &&
    !selectedGroupBlocksCustom &&
    !everyGroupBlocksCustom;
  const showFlatCustomEntry =
    showCustomEntry &&
    !groupedOptions &&
    !allOptions.some((option) => option.value === customValue);
  const hasVisibleRows = groupedOptions
    ? (visibleGroups?.length ?? 0) > 0 || showUngroupedCustomEntry
    : visibleOptions.length > 0 || showFlatCustomEntry;

  return (
    <Popover open={open} onOpenChange={setOpen} modal={false}>
      <PopoverTrigger
        asChild
        role="combobox"
        aria-label={props["aria-label"] ?? placeholder}
      >
        <Button
          {...props}
          variant={variant}
          role="combobox"
          disabled={disabled || (allOptions.length === 0 && !allowCustomEntry)}
          aria-expanded={open}
          aria-controls={listboxId}
          className={cn(
            "w-full gap-2 justify-between font-normal text-sm",
            hasError && "border-destructive!",
            className,
          )}
        >
          {value ? (
            <div className="flex items-center gap-2">
              {selectedIcon && <div className="w-4 h-4">{selectedIcon}</div>}
              {selectedOption?.label || value}
              {custom &&
                value &&
                !allOptions.find((framework) => framework.value === value) && (
                  <Badge variant="outline" className="text-xs">
                    {t("customBadge")}
                  </Badge>
                )}
            </div>
          ) : allOptions.length === 0 && !allowCustomEntry ? (
            noOptionsPlaceholder
          ) : (
            placeholder
          )}
          <ChevronsUpDownIcon className="ml-2 h-4 w-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="p-0 w-(--radix-popover-trigger-width)"
        onOpenAutoFocus={(e) => e.preventDefault()}
      >
        <Command shouldFilter={false}>
          <CommandInput
            // Located by test id, not by placeholder: the copy changes with
            // `custom` and is the sort of thing that gets reworded.
            data-testid="model-search-input"
            placeholder={searchBoxPlaceholder}
            value={searchValue}
            onValueChange={setSearchValue}
          />
          {showFlatPreviewHint && (
            <p className="px-3 py-2 text-xs text-muted-foreground">
              {t("preview", {
                limit: previewLimit ?? 0,
                count: options?.length ?? 0,
              })}
            </p>
          )}
          <CommandList
            id={listboxId}
            className="max-h-[300px] overflow-y-auto"
            onWheel={(e) => e.stopPropagation()}
          >
            {!hasVisibleRows && (
              <div className="py-6 text-center text-sm">
                {noOptionsPlaceholder}
              </div>
            )}
            {groupedOptions ? (
              <>
                {visibleGroups?.map((group) => {
                  const groupProvider =
                    group.provider ?? group.options[0]?.provider;
                  const showCustom =
                    showCustomEntry &&
                    group.allowCustom !== false &&
                    !group.options.some(
                      (option) => option.value === customValue,
                    );
                  return (
                    <CommandGroup
                      key={group.group}
                      data-testid={
                        groupProvider
                          ? `model-group-${groupProvider}`
                          : undefined
                      }
                      heading={
                        <div className="flex items-center gap-2">
                          {group.icon && (
                            <div className="w-4 h-4">{group.icon}</div>
                          )}
                          <span>{group.group}</span>
                          {groupProvider && providerBadges[groupProvider] && (
                            <Badge variant="secondary" className="text-xs">
                              {providerBadges[groupProvider]}
                            </Badge>
                          )}
                        </div>
                      }
                    >
                      {group.options.length === 0 && !showCustom ? (
                        <CommandItem
                          disabled
                          className="text-muted-foreground ml-6"
                        >
                          {t("noCustomModels")}
                        </CommandItem>
                      ) : (
                        group.options.map((option) => {
                          const itemProvider = option.provider ?? groupProvider;
                          const itemKey = itemProvider
                            ? `${itemProvider}:${option.value}`
                            : option.value;
                          return (
                            <CommandItem
                              key={itemKey}
                              value={itemKey}
                              // The capability icons and the context-length
                              // badge below are descendants of this option, so
                              // without an explicit label the accessible name
                              // becomes "<model> Tools: supported ... 128K".
                              // Name the option after the model it selects.
                              aria-label={option.label}
                              data-testid={`model-option-${option.value}`}
                              onSelect={() => {
                                if (
                                  option.value !== value ||
                                  itemProvider !== selectedProvider
                                ) {
                                  onValueChange(option.value, itemProvider);
                                }
                                setOpen(false);
                              }}
                            >
                              <CheckIcon
                                className={cn(
                                  "mr-2 h-4 w-4",
                                  isSelectedRow(
                                    option,
                                    value,
                                    selectedProvider,
                                    group,
                                  )
                                    ? "opacity-100"
                                    : "opacity-0",
                                )}
                              />
                              <div className="flex items-center gap-2">
                                {(option.icon ?? group.icon) && (
                                  <span className="h-4 w-4">
                                    {option.icon ?? group.icon}
                                  </span>
                                )}
                                {option.label}
                              </div>
                              {option.model && (
                                <CapabilityStrip model={option.model} />
                              )}
                            </CommandItem>
                          );
                        })
                      )}
                      {group.matchCount > MODELS_PER_PROVIDER && (
                        <CommandItem
                          value={`__toggle-${group.group}`}
                          aria-label={
                            group.options.length < group.matchCount
                              ? t("moreGroup", {
                                  count:
                                    group.matchCount - group.options.length,
                                  group: group.group,
                                })
                              : t("fewerGroup", { group: group.group })
                          }
                          data-testid={
                            groupProvider
                              ? `model-group-toggle-${groupProvider}`
                              : undefined
                          }
                          className="text-xs text-muted-foreground"
                          onSelect={() => toggleGroup(group.group)}
                        >
                          {group.options.length < group.matchCount
                            ? t("more", {
                                count: group.matchCount - group.options.length,
                              })
                            : t("fewer")}
                        </CommandItem>
                      )}
                      {group.deprecatedCount > 0 && (
                        <CommandItem
                          value={`__deprecated-${group.group}`}
                          aria-label={
                            deprecatedGroups.has(group.group)
                              ? t("hideGroup", { group: group.group })
                              : t("showGroup", {
                                  count: group.deprecatedCount,
                                  group: group.group,
                                })
                          }
                          data-testid={
                            groupProvider
                              ? `model-group-deprecated-${groupProvider}`
                              : undefined
                          }
                          className="text-xs text-muted-foreground"
                          onSelect={() => toggleDeprecated(group.group)}
                        >
                          {deprecatedGroups.has(group.group)
                            ? t("hideRetiring")
                            : t("showRetiring", {
                                count: group.deprecatedCount,
                              })}
                        </CommandItem>
                      )}
                      {showCustom && (
                        <CommandItem
                          value={`${group.group}-${customValue}`}
                          aria-label={
                            groupProvider
                              ? t("useProvider", {
                                  provider: groupProvider,
                                  value: customValue,
                                })
                              : t("useValue", { value: customValue })
                          }
                          data-testid={`model-custom-option-${groupProvider ?? "unknown"}-${customValue}`}
                          onSelect={() => {
                            if (
                              customValue !== value ||
                              groupProvider !== selectedProvider
                            ) {
                              onValueChange(customValue, groupProvider);
                            }
                            setOpen(false);
                          }}
                        >
                          <CheckIcon
                            className={cn(
                              "mr-2 h-4 w-4",
                              value === customValue &&
                                (!selectedProvider ||
                                  selectedProvider === groupProvider)
                                ? "opacity-100"
                                : "opacity-0",
                            )}
                          />
                          <div className="flex items-center gap-2">
                            {/* "Use" rather than the bare name: the row sits
                                among search results, and without a verb it
                                reads as one more model that already exists
                                rather than the thing that adds yours. */}
                            {groupProvider
                              ? t.rich("useTagged", {
                                  provider: groupProvider,
                                  value: customValue,
                                  tag: (chunks) => (
                                    <span className="rounded-sm bg-muted px-1 font-mono text-xs text-muted-foreground">
                                      {chunks}
                                    </span>
                                  ),
                                })
                              : t("useQuoted", { value: customValue })}
                            <span className="text-xs text-foreground p-1 rounded-md bg-muted">
                              {t("custom")}
                            </span>
                          </div>
                        </CommandItem>
                      )}
                    </CommandGroup>
                  );
                })}
                {showUngroupedCustomEntry && (
                  <CommandGroup>
                    <CommandItem
                      value={customValue}
                      aria-label={customValue}
                      data-testid={`model-custom-option-${customValue}`}
                      onSelect={() => {
                        if (customValue !== value) {
                          onValueChange(customValue, selectedProvider);
                        }
                        setOpen(false);
                      }}
                    >
                      <CheckIcon
                        className={cn(
                          "mr-2 h-4 w-4",
                          value === customValue ? "opacity-100" : "opacity-0",
                        )}
                      />
                      <div className="flex items-center gap-2">
                        {t("useQuoted", { value: customValue })}
                        <span className="text-xs text-foreground p-1 rounded-md bg-muted">
                          {t("custom")}
                        </span>
                      </div>
                    </CommandItem>
                  </CommandGroup>
                )}
              </>
            ) : (
              <CommandGroup>
                {visibleOptions.map((option) => (
                  <CommandItem
                    key={option.value}
                    value={option.value}
                    aria-label={option.label}
                    data-testid={`model-option-${option.value}`}
                    onSelect={() => {
                      if (
                        option.value !== value ||
                        option.provider !== selectedProvider
                      ) {
                        onValueChange(option.value, option.provider);
                      }
                      setOpen(false);
                    }}
                  >
                    <CheckIcon
                      className={cn(
                        "mr-2 h-4 w-4",
                        isSelectedRow(option, value, selectedProvider)
                          ? "opacity-100"
                          : "opacity-0",
                      )}
                    />
                    <div className="flex items-center gap-2">
                      {option.icon && (
                        <span className="h-4 w-4">{option.icon}</span>
                      )}
                      {option.label}
                    </div>
                  </CommandItem>
                ))}
                {showFlatPreviewHint && (
                  <CommandItem
                    value="__show-all-models"
                    aria-label={t("showAll", { count: options?.length ?? 0 })}
                    data-testid="model-show-all-options"
                    className="text-xs text-muted-foreground"
                    onSelect={() => setShowAllFlatOptions(true)}
                  >
                    {t("showAll", { count: options?.length ?? 0 })}
                  </CommandItem>
                )}
                {showFlatCustomEntry && (
                  <CommandItem
                    value={customValue}
                    aria-label={customValue}
                    data-testid={`model-custom-option-${customValue}`}
                    onSelect={() => {
                      if (customValue !== value) {
                        onValueChange(customValue);
                      }
                      setOpen(false);
                    }}
                  >
                    <CheckIcon
                      className={cn(
                        "mr-2 h-4 w-4",
                        value === customValue ? "opacity-100" : "opacity-0",
                      )}
                    />
                    <div className="flex items-center gap-2">
                      {t("useQuoted", { value: customValue })}
                      <span className="text-xs text-foreground p-1 rounded-md bg-muted">
                        {t("custom")}
                      </span>
                    </div>
                  </CommandItem>
                )}
              </CommandGroup>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}
