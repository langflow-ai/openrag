import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import type { Connector } from "@/app/api/queries/useGetConnectorsQuery";
import { renderWithProviders } from "@/test-utils/render";
import PluginSettingsDialog from "./plugin-settings-dialog";

const endpoint = "/api/connectors/sharepoint_onprem/directory";
const profile = { origin: "https://sharepoint.example", domain: "CORP" };
const connector: Connector = {
  id: "sharepoint_onprem",
  name: "SharePoint Server",
  description: "On-premises documents",
  type: "sharepoint_onprem",
  icon: "",
  available: true,
  status: "not_connected",
  configFields: [
    { name: "root_url", label: "Server URL", type: "text", required: true },
  ],
};
const defaults = http.get(
  "/api/connectors/sharepoint_onprem/plugin-defaults",
  () => HttpResponse.json({ config: {} }),
);
const dialog = (
  <PluginSettingsDialog connector={connector} setOpen={() => {}} />
);

describe("SharePoint directory integration", () => {
  it.each([
    ["no deployment profile", 200],
    ["no administrator permission", 403],
  ])("shows only the connection form with %s", async (_, status) => {
    const { queryClient } = renderWithProviders(dialog, {
      handlers: [
        defaults,
        http.get(endpoint, () =>
          HttpResponse.json({ profile: null, enabled: false }, { status }),
        ),
      ],
    });

    expect(
      await screen.findByRole("textbox", { name: "Server URL" }),
    ).toBeVisible();
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(
      screen.queryByRole("tab", { name: "Advanced" }),
    ).not.toBeInTheDocument();
  });

  it("tests and saves the approved profile without entering a secret", async () => {
    const user = userEvent.setup();
    renderWithProviders(dialog, {
      handlers: [
        defaults,
        http.get(endpoint, () =>
          HttpResponse.json({ profile, enabled: false }),
        ),
        http.post(`${endpoint}/test`, () =>
          HttpResponse.json({ verified: true }),
        ),
        http.put(endpoint, async ({ request }) => {
          expect(await request.json()).toEqual({ profile });
          return HttpResponse.json({ profile, enabled: true });
        }),
      ],
    });
    const url = await screen.findByRole("textbox", { name: "Server URL" });
    await user.type(url, "https://reader.example");
    await user.click(await screen.findByRole("tab", { name: "Advanced" }));
    expect(
      screen.queryByRole("textbox", { name: "Server URL" }),
    ).not.toBeInTheDocument();
    const select = await screen.findByRole("combobox", {
      name: "Directory profile",
    });
    expect(select).toHaveValue("off");
    await user.click(
      screen.getByRole("button", { name: /test directory connection/i }),
    );
    await screen.findByText(/bind and search base verified/);
    await user.selectOptions(select, "approved");
    await user.click(screen.getByRole("button", { name: /save changes/i }));
    await screen.findByText("Directory settings saved.");
    expect(
      screen.getByRole("button", { name: /save changes/i }),
    ).toBeDisabled();
    expect(screen.queryByLabelText(/password/i)).not.toBeInTheDocument();
    await user.click(screen.getByRole("tab", { name: "Connection" }));
    expect(screen.getByRole("textbox", { name: "Server URL" })).toHaveValue(
      "https://reader.example",
    );
    await user.click(screen.getByRole("tab", { name: "Advanced" }));
    expect(
      screen.getByRole("combobox", { name: "Directory profile" }),
    ).toHaveValue("approved");
  });

  it("keeps the form editable after a directory test fails", async () => {
    const user = userEvent.setup();
    renderWithProviders(dialog, {
      handlers: [
        defaults,
        http.get(endpoint, () =>
          HttpResponse.json({ profile, enabled: false }),
        ),
        http.post(
          `${endpoint}/test`,
          () => new HttpResponse(null, { status: 503 }),
        ),
      ],
    });
    await user.click(await screen.findByRole("tab", { name: "Advanced" }));
    await user.click(
      await screen.findByRole("button", { name: /test directory connection/i }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not verify the directory connection",
    );
    expect(
      screen.getByRole("combobox", { name: "Directory profile" }),
    ).toBeEnabled();
  });
});
