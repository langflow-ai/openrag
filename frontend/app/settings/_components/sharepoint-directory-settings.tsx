"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { apiClient } from "@/lib/api-client";

const endpoint = "/connectors/sharepoint_onprem/directory";
const queryKey = ["sharepoint-directory"] as const;

interface DirectorySettings {
  profile: { origin: string; domain: string } | null;
  enabled: boolean;
}

export function useSharePointDirectorySettings(enabled: boolean) {
  return useQuery({
    enabled,
    queryKey,
    queryFn: async ({ signal }) => {
      const response = await apiClient.get<DirectorySettings>(endpoint, {
        signal,
      });
      if ([401, 403, 404].includes(response.status)) return null;
      if (response.status !== 200)
        throw new Error("Directory settings unavailable");
      return response.data;
    },
    retry: false,
  });
}

export function SharePointDirectorySettings({
  profile,
  enabled: savedEnabled,
}: {
  profile: NonNullable<DirectorySettings["profile"]>;
  enabled: boolean;
}) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<boolean>();
  const save = useMutation({
    mutationFn: async (profile: DirectorySettings["profile"]) => {
      const response = await apiClient.put<DirectorySettings>(endpoint, {
        profile,
      });
      if (response.status !== 200)
        throw new Error("Could not save directory settings");
      return response.data;
    },
    onSuccess: (settings) => {
      queryClient.setQueryData(queryKey, settings);
      setDraft(undefined);
    },
  });
  const test = useMutation({
    mutationFn: async () => {
      const response = await apiClient.post<{ verified: boolean }>(
        `${endpoint}/test`,
      );
      if (response.status !== 200 || response.data?.verified !== true)
        throw new Error("Directory connection failed");
    },
  });
  const enabled = draft ?? savedEnabled;
  const busy = save.isPending || test.isPending;

  return (
    <div className="space-y-4 text-sm">
      <div className="space-y-1">
        <h3 className="font-semibold">Directory integration</h3>
        <p className="text-muted-foreground">
          This profile applies to all connections to this farm and domain. Users
          still connect with their own SharePoint credentials.
        </p>
      </div>
      <div className="space-y-2">
        <Label htmlFor="sharepoint-directory-profile">Directory profile</Label>
        <select
          id="sharepoint-directory-profile"
          className="block min-h-10 w-full max-w-xl rounded-md border bg-background px-3 text-foreground"
          value={enabled ? "approved" : "off"}
          disabled={busy}
          onChange={(event) => {
            setDraft(event.target.value === "approved");
            save.reset();
            test.reset();
          }}
        >
          <option value="off">Off</option>
          <option value="approved">
            {profile.origin} · {profile.domain}
          </option>
        </select>
      </div>
      <p className="text-muted-foreground">
        The deployment manages the directory server and bind secret.
      </p>
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" disabled={busy} onClick={() => test.mutate()}>
          {test.isPending ? "Testing…" : "Test directory connection"}
        </Button>
        <Button
          disabled={busy || enabled === savedEnabled}
          onClick={() => save.mutate(enabled ? profile : null)}
        >
          {save.isPending ? "Saving…" : "Save changes"}
        </Button>
      </div>
      {test.isSuccess && (
        <p role="status">
          Directory bind and search base verified. Group access was not tested.
        </p>
      )}
      {test.isError && (
        <p role="alert" className="text-destructive">
          Could not verify the directory connection. Ask the deployment operator
          to check reachability, certificate trust, and the bind secret.
        </p>
      )}
      {save.isSuccess && <p role="status">Directory settings saved.</p>}
      {save.isError && (
        <p role="alert" className="text-destructive">
          Could not save directory settings. Retry or contact the deployment
          operator.
        </p>
      )}
    </div>
  );
}
