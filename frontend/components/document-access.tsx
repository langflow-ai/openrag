"use client";

import { ChevronDown, Search, Star } from "lucide-react";
import { useMemo, useState } from "react";
import type {
  File as KnowledgeFile,
  PrincipalLabel,
} from "@/app/api/queries/useGetSearchQuery";
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible";
import { Input } from "@/components/ui/input";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

/** Groups longer than this get a search box. */
const SEARCH_THRESHOLD = 8;

interface Entry {
  key: string;
  name: string;
  /** Tooltip text: the identifiers behind the display name. */
  detail: string;
  tone: "user" | "group";
  note?: string;
  /** A group member who is also granted access on the document itself. */
  alsoDirect?: boolean;
}

type Access = Pick<
  KnowledgeFile,
  | "allowed_users"
  | "allowed_groups"
  | "allowed_principals"
  | "allowed_principal_labels"
  | "connector_type"
  | "sharepoint_group_member_details_enabled"
>;

type AccessView =
  | { layout: "flat"; users: Entry[]; principals: Entry[]; groups: Entry[] }
  | { layout: "group-names"; direct: Entry[]; groups: Entry[] }
  | {
      layout: "group-members";
      direct: Entry[];
      groups: { group: Entry; members: Entry[] }[];
    };

/**
 * Who can read a document, for the Document Details list.
 *
 * Connectors that record how access was granted (label `direct` / `via`) get
 * "Direct access" plus expandable groups listing their members. Everything
 * else keeps the flat Allowed users / principals / groups lists. Display only:
 * access is enforced from allowed_users / allowed_principals, not labels.
 */
export function DocumentAccess({ file }: { file: Access | undefined }) {
  // Groups can list thousands of members; rebuild only when the file changes.
  const access = useMemo(() => buildAccess(file), [file]);
  if (access.layout === "flat") {
    return (
      <>
        <EntryList title="Allowed users" entries={access.users} />
        <EntryList title="Allowed principals" entries={access.principals} />
        <EntryList title="Allowed groups" entries={access.groups} />
      </>
    );
  }
  return (
    <>
      <EntryList title="Direct access" entries={access.direct} />
      {access.layout === "group-names" ? (
        <EntryList title="Groups" entries={access.groups} />
      ) : access.groups.length > 0 ? (
        <Row title="Groups">
          <div className="space-y-1">
            {access.groups.map(({ group, members }) => (
              <GroupRow key={group.key} group={group} members={members} />
            ))}
          </div>
        </Row>
      ) : null}
    </>
  );
}

function namedEntry(
  principal: string,
  tone: Entry["tone"],
  label?: PrincipalLabel,
): Entry {
  return {
    key: principal,
    name: label?.display_name || label?.external_id || principal,
    detail: [label?.external_id, principal].filter(Boolean).join(" · "),
    tone,
  };
}

/** Whether any label says how access was granted (`direct` / `via`). */
function recordsGrants(labels: PrincipalLabel[]): boolean {
  return labels.some(
    (label) => label.direct !== undefined || (label.via?.length ?? 0) > 0,
  );
}

function buildAccess(file: Access | undefined): AccessView {
  const labels = file?.allowed_principal_labels ?? [];
  const sharePointOnPrem = file?.connector_type === "sharepoint_onprem";
  if (sharePointOnPrem && !file.sharepoint_group_member_details_enabled) {
    if (!recordsGrants(labels)) {
      // Indexed before grants were recorded: a user label cannot be told
      // apart from a group member, so show group names only.
      const byPrincipal = new Map(
        labels.map((label) => [label.principal, label]),
      );
      return {
        layout: "group-names",
        direct: [],
        groups: (file.allowed_groups ?? []).map((group) =>
          namedEntry(group, "group", byPrincipal.get(group)),
        ),
      };
    }
    // Enforcement lists include expanded members; only proven direct grants
    // can be shown without falling back to member names, logins or groups.
    const direct: Entry[] = [];
    const groups: Entry[] = [];
    for (const label of labels) {
      if (label.direct !== true) continue;
      if (label.kind === "group") {
        groups.push(namedEntry(label.principal, "group", label));
      } else {
        direct.push(namedEntry(label.principal, "user", label));
      }
    }
    return { layout: "group-names", direct, groups };
  }

  const byPrincipal = new Map(labels.map((label) => [label.principal, label]));
  // allowed_users holds e-mails or connector logins; labels carry both.
  const byIdentifier = new Map(
    labels.flatMap((label) =>
      [label.email, label.external_id]
        .filter((id): id is string => Boolean(id))
        .map((id) => [id.toLowerCase(), label] as const),
    ),
  );
  const groupIds = new Set(file?.allowed_groups ?? []);
  const named = (principal: string, tone: Entry["tone"]) =>
    namedEntry(principal, tone, byPrincipal.get(principal));
  // One row per person: an e-mail stored as sent and lower-cased resolves to
  // the same label, so rows are keyed by label (else by the raw value).
  const users = new Map<string, Entry>();
  const unlabelledUsers: Entry[] = [];
  for (const user of file?.allowed_users ?? []) {
    const label = byIdentifier.get(user.toLowerCase());
    const key = label?.principal ?? user;
    if (users.has(key)) continue;
    const entry: Entry = {
      key,
      name: label?.display_name || user,
      detail: user,
      tone: "user",
    };
    users.set(key, entry);
    if (!label) unlabelledUsers.push(entry);
  }
  const userPrincipals = (file?.allowed_principals ?? []).filter(
    (principal) => !groupIds.has(principal),
  );

  if (!recordsGrants(labels)) {
    return {
      layout: "flat",
      users: [...users.values()],
      principals: userPrincipals.map((p) => named(p, "user")),
      groups: [...groupIds].map((g) => named(g, "group")),
    };
  }

  const direct: Entry[] = [];
  // One pass over the labels: a member is listed under every group it came
  // through.
  const membersByGroup = new Map<string, Entry[]>();
  for (const label of labels) {
    const isGroup = label.kind === "group";
    const entry = named(label.principal, isGroup ? "group" : "user");
    // A user label without direct/via says nothing about how access was
    // granted; it is still access, so it is listed here, not dropped.
    if (
      !isGroup &&
      (label.direct || (label.direct === undefined && !label.via?.length))
    ) {
      direct.push(entry);
    }
    const member = isGroup
      ? { ...entry, note: "nested group" }
      : { ...entry, alsoDirect: label.direct === true };
    for (const group of label.via ?? []) {
      const members = membersByGroup.get(group);
      if (members) members.push(member);
      else membersByGroup.set(group, [member]);
    }
  }
  // A SharePoint file indexed with the flag off can have unlabelled
  // group members. After enabling, wait for a re-sync to display them.
  if (!sharePointOnPrem) {
    direct.push(...unlabelledUsers);
    for (const principal of userPrincipals) {
      if (!byPrincipal.has(principal)) direct.push(named(principal, "user"));
    }
  }
  // Top-level groups: granted on the file, not only nested inside another group.
  const groups: { group: Entry; members: Entry[] }[] = [];
  for (const group of groupIds) {
    const grantedDirectly = byPrincipal.get(group)?.direct;
    if (grantedDirectly === false || (sharePointOnPrem && !grantedDirectly)) {
      continue;
    }
    groups.push({
      group: named(group, "group"),
      members: membersByGroup.get(group) ?? [],
    });
  }
  return { layout: "group-members", direct, groups };
}

function GroupRow({ group, members }: { group: Entry; members: Entry[] }) {
  const [query, setQuery] = useState("");
  if (members.length === 0) {
    // Zero members is ambiguous: an empty group, a directory group the source
    // cannot expand, or a group whose membership is hidden.
    return (
      <div className="flex items-center gap-2 py-1 pl-5">
        <EntryLine entry={group} />
        <Tooltip>
          <TooltipTrigger asChild>
            <span
              tabIndex={0}
              className="ml-auto shrink-0 rounded-full border px-2 text-xs text-muted-foreground focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
            >
              no members listed
            </span>
          </TooltipTrigger>
          <TooltipContent>
            No members were recorded for this group. It may be empty, or the
            source may not share its members.
          </TooltipContent>
        </Tooltip>
      </div>
    );
  }
  const needle = query.trim().toLowerCase();
  const shown = needle
    ? members.filter((m) =>
        `${m.name} ${m.detail}`.toLowerCase().includes(needle),
      )
    : members;
  return (
    <Collapsible>
      {/* The button is the only focus target; its tooltip carries the
          group's identifiers. */}
      <Tooltip>
        <TooltipTrigger asChild>
          <CollapsibleTrigger className="group flex w-full items-center gap-1 rounded py-1 text-left hover:bg-muted/50 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring">
            <ChevronDown
              aria-hidden
              className="h-4 w-4 shrink-0 -rotate-90 text-muted-foreground transition-transform group-aria-expanded:rotate-0"
            />
            <EntryLine entry={group} focusable={false} />
            <span
              aria-hidden
              className="ml-auto shrink-0 rounded-full border px-2 text-xs text-muted-foreground"
            >
              {members.length}
            </span>
            <span className="sr-only">{members.length} members</span>
          </CollapsibleTrigger>
        </TooltipTrigger>
        <TooltipContent>{group.detail}</TooltipContent>
      </Tooltip>
      <CollapsibleContent className="pl-5 pt-1">
        {/* Kept while a query is set, so a filter can always be cleared. */}
        {(members.length > SEARCH_THRESHOLD || query) && (
          <Input
            icon={<Search className="h-4 w-4" />}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder={`Search ${members.length} members`}
            aria-label={`Search members of ${group.name}`}
            className="mb-1"
            inputClassName="h-8 text-xs"
          />
        )}
        <ul className="max-h-56 space-y-1 overflow-y-auto pr-1">
          {shown.map((member) => (
            <li key={member.key} className="flex items-center gap-2">
              <EntryLine entry={member} />
              {member.note && (
                <span className="ml-auto shrink-0 text-xs text-muted-foreground">
                  {member.note}
                </span>
              )}
              {member.alsoDirect && (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span
                      role="img"
                      tabIndex={0}
                      aria-label="Also has direct access"
                      className="ml-auto shrink-0 rounded-sm text-amber-700 dark:text-amber-500 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      <Star aria-hidden className="h-3.5 w-3.5 fill-current" />
                    </span>
                  </TooltipTrigger>
                  <TooltipContent>Also has direct access</TooltipContent>
                </Tooltip>
              )}
            </li>
          ))}
          {shown.length === 0 && (
            <li className="py-1 text-xs text-muted-foreground">No match</li>
          )}
        </ul>
      </CollapsibleContent>
    </Collapsible>
  );
}

function Row({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <div className="pb-2.5 lg:grid lg:grid-cols-3 lg:gap-4 lg:pb-0 lg:mb-2.5">
      <dt className="text-sm/6 text-muted-foreground">{title}</dt>
      <dd className="min-w-0 text-sm/6 text-foreground lg:col-span-2">
        {children}
      </dd>
    </div>
  );
}

function EntryList({ title, entries }: { title: string; entries: Entry[] }) {
  if (entries.length === 0) return null;
  return (
    <Row title={title}>
      <div className="space-y-2">
        {entries.map((entry) => (
          <div key={entry.key} className="flex w-full items-center gap-2">
            <EntryLine entry={entry} />
          </div>
        ))}
      </div>
    </Row>
  );
}

/**
 * Avatar and name. `focusable` (default) makes the name a keyboard tooltip
 * trigger for its identifiers; pass false inside an interactive parent, which
 * then owns focus and the tooltip.
 */
function EntryLine({
  entry,
  focusable = true,
}: {
  entry: Entry;
  focusable?: boolean;
}) {
  return (
    <>
      <span
        className={cn(
          "inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-xs font-medium",
          entry.tone === "user"
            ? "bg-blue-100 dark:bg-blue-900 text-blue-800 dark:text-blue-200"
            : "bg-green-100 dark:bg-green-900 text-green-800 dark:text-green-200",
        )}
      >
        {entry.name.charAt(0).toUpperCase()}
      </span>
      {focusable ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <span
              tabIndex={0}
              className="min-w-0 truncate text-sm rounded-sm focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
            >
              {entry.name}
            </span>
          </TooltipTrigger>
          <TooltipContent>{entry.detail}</TooltipContent>
        </Tooltip>
      ) : (
        <span className="min-w-0 truncate text-sm">{entry.name}</span>
      )}
    </>
  );
}
