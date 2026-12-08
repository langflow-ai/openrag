import type { RequestHandler } from "msw";
import { HttpResponse, http } from "msw";
import { describe, expect, it, vi } from "vitest";
import { IngestionTab } from "@/app/settings/_components/ingestion-tab";
import { authPresets, withAuth } from "@/test-utils/fixtures/auth";
import { makeSettings } from "@/test-utils/fixtures/settings";
import { server } from "@/test-utils/msw/server";
import {
  act,
  fireEvent,
  renderWithProviders,
  screen,
  userEvent,
  waitFor,
} from "@/test-utils/render";

// ── Global mocks ─────────────────────────────────────────────────────────────

vi.mock("@/lib/analytics", () => ({ trackButton: vi.fn() }));

// Avoid BrandProvider needing its own auth bootstrap; the component only reads
// isCloudBrand to conditionally show one UI branch.
vi.mock("@/contexts/brand-context", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/contexts/brand-context")>()),
  useIsCloudBrand: () => false,
}));

// Suppress toasts — we're not asserting on them here and they can leak into
// unrelated assertions through aria-live regions.
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

// ── Helpers ───────────────────────────────────────────────────────────────────

/**
 * Default GET handlers for every test.
 * - /api/settings  → 1024 / 50 chunk settings, VLM disabled so the auto-select
 *                    effect never fires an extra /api/models/catalog request.
 * - /api/models/catalog → empty provider list; prevents unhandled-request error
 *                          from useGetModelCatalogQuery (always enabled for authed users).
 */
function baseHandlers(
  knowledge: { chunk_size: number; chunk_overlap: number } = {
    chunk_size: 1024,
    chunk_overlap: 50,
  },
): RequestHandler[] {
  return [
    http.get("/api/settings", () =>
      HttpResponse.json(
        makeSettings({
          knowledge,
          show_vlm_settings: false,
        }),
      ),
    ),
    http.get("/api/models/catalog", () => HttpResponse.json({ providers: [] })),
    http.get("/api/models/providers", () => HttpResponse.json({})),
  ];
}

function renderSection(
  extraHandlers: RequestHandler[] = [],
  knowledge?: { chunk_size: number; chunk_overlap: number },
  auth = authPresets.admin,
) {
  return renderWithProviders(<IngestionTab />, {
    providers: ["tooltip", "auth", "unsavedChanges"],
    auth,
    handlers: [...baseHandlers(knowledge), ...extraHandlers],
  });
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe("IngestSettingsSection", () => {
  // ── Baseline ──────────────────────────────────────────────────────────────

  describe("initial load", () => {
    it("labels the file-processing controls as Ingest configuration", async () => {
      renderSection();

      expect(
        await screen.findByRole("heading", { name: "Ingest configuration" }),
      ).toBeInTheDocument();
    });

    it("populates chunk size and overlap from server", async () => {
      // Use server values that differ from the component defaults (1024 / 50)
      // so this test fails if server→form synchronization stops working.
      renderSection([], { chunk_size: 768, chunk_overlap: 128 });

      expect(
        await screen.findByRole("spinbutton", { name: /chunk size/i }),
      ).toHaveValue(768);
      expect(
        screen.getByRole("spinbutton", { name: /chunk overlap/i }),
      ).toHaveValue(128);
    });
  });

  // ── Group 1: Validation error display ─────────────────────────────────────

  describe("validation error display", () => {
    it("shows no error on load with valid settings", async () => {
      renderSection();

      // Wait for the form to fully render after auth + settings load.
      await screen.findByRole("spinbutton", { name: /chunk size/i });
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });

    it("shows 'Chunk size must be at least 1' when chunk size is set to 0", async () => {
      renderSection();

      const input = await screen.findByRole("spinbutton", {
        name: /chunk size/i,
      });
      fireEvent.change(input, { target: { value: "0" } });

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Chunk size must be at least 1",
      );
    });

    it("shows 'Chunk overlap must be less than chunk size' when overlap equals chunk size", async () => {
      renderSection();

      await screen.findByRole("spinbutton", { name: /chunk size/i });
      const overlapInput = screen.getByRole("spinbutton", {
        name: /chunk overlap/i,
      });
      fireEvent.change(overlapInput, { target: { value: "1024" } });

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Chunk overlap must be less than chunk size",
      );
    });

    it("clears the error when the user corrects invalid values", async () => {
      renderSection();

      const input = await screen.findByRole("spinbutton", {
        name: /chunk size/i,
      });

      // Introduce error.
      fireEvent.change(input, { target: { value: "0" } });
      expect(await screen.findByRole("alert")).toBeInTheDocument();

      // Fix it.
      fireEvent.change(input, { target: { value: "512" } });
      await waitFor(() => {
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      });
    });
  });

  // ── Group 2: Save button disabled state ───────────────────────────────────

  describe("save button disabled state", () => {
    it("is disabled when chunk size is 0", async () => {
      renderSection();

      const input = await screen.findByRole("spinbutton", {
        name: /chunk size/i,
      });
      fireEvent.change(input, { target: { value: "0" } });

      expect(
        screen.getByRole("button", { name: /save changes/i }),
      ).toBeDisabled();
    });

    it("is disabled when overlap equals chunk size", async () => {
      renderSection();

      await screen.findByRole("spinbutton", { name: /chunk size/i });
      const overlapInput = screen.getByRole("spinbutton", {
        name: /chunk overlap/i,
      });
      fireEvent.change(overlapInput, { target: { value: "1024" } });

      expect(
        screen.getByRole("button", { name: /save changes/i }),
      ).toBeDisabled();
    });

    it("is enabled when settings are valid and dirty (user changed a value)", async () => {
      renderSection();

      const input = await screen.findByRole("spinbutton", {
        name: /chunk size/i,
      });
      fireEvent.change(input, { target: { value: "512" } });

      await waitFor(() => {
        expect(
          screen.getByRole("button", { name: /save changes/i }),
        ).toBeEnabled();
      });
    });

    it("is disabled when form is clean (server values match state)", async () => {
      renderSection();

      // Wait for settings to load — state now matches server (1024 / 50).
      await screen.findByRole("spinbutton", { name: /chunk size/i });

      expect(
        screen.getByRole("button", { name: /save changes/i }),
      ).toBeDisabled();
    });
  });

  // ── Group 3: Save handler blocked ─────────────────────────────────────────

  describe("save handler blocked", () => {
    it("does not POST /api/settings when chunk size is 0 (button is disabled)", async () => {
      let postCalled = false;
      server.use(
        http.post("/api/settings", () => {
          postCalled = true;
          return HttpResponse.json({
            message: "ok",
            settings: makeSettings({ show_vlm_settings: false }),
          });
        }),
      );

      renderSection();

      const input = await screen.findByRole("spinbutton", {
        name: /chunk size/i,
      });
      fireEvent.change(input, { target: { value: "0" } });

      const saveButton = screen.getByRole("button", {
        name: /save changes/i,
      });
      expect(saveButton).toBeDisabled();
      expect(postCalled).toBe(false);
    });
  });

  // ── Group 4: userEdited ref prevents background sync overwrite ─────────────

  describe("userEdited ref / background sync", () => {
    it("background refetch does NOT overwrite user-entered chunk size", async () => {
      const { queryClient } = renderSection();

      // Wait for initial load.
      const input = await screen.findByRole("spinbutton", {
        name: /chunk size/i,
      });
      expect(input).toHaveValue(1024);

      // User edits the field → userEdited = true.
      fireEvent.change(input, { target: { value: "512" } });
      expect(input).toHaveValue(512);

      // Simulate a background refetch that returns a DIFFERENT valid server
      // value (999). Returning the same 1024 would let TanStack Query preserve
      // the settings.knowledge reference via structural sharing, so the guarded
      // sync effect might never run and the assertion could pass trivially.
      let refetchCompleted = false;
      server.use(
        http.get("/api/settings", () => {
          refetchCompleted = true;
          return HttpResponse.json(
            makeSettings({
              knowledge: { chunk_size: 999, chunk_overlap: 50 },
              show_vlm_settings: false,
            }),
          );
        }),
      );

      await act(async () => {
        await queryClient.invalidateQueries({ queryKey: ["settings"] });
      });

      // The refetch really happened and returned new data...
      expect(refetchCompleted).toBe(true);
      // ...yet the user's edit must be preserved (not overwritten by 999): the
      // sync effect should have been short-circuited by
      // userEditedRef.current === true.
      expect(
        screen.getByRole("spinbutton", { name: /chunk size/i }),
      ).toHaveValue(512);
    });

    it("resumes background sync after the user reverts an edit back to the saved value", async () => {
      // Regression test for the sticky-userEdited bug: editing a value and then
      // changing it back leaves the form clean, so a later server change must
      // be adopted rather than skipped (which would show stale values and let
      // Save submit them).
      const { queryClient } = renderSection();

      const input = await screen.findByRole("spinbutton", {
        name: /chunk size/i,
      });
      expect(input).toHaveValue(1024);

      // Edit, then revert back to the saved value — form is clean again.
      fireEvent.change(input, { target: { value: "512" } });
      expect(input).toHaveValue(512);
      fireEvent.change(input, { target: { value: "1024" } });
      expect(input).toHaveValue(1024);

      // The server value genuinely changes underneath the (clean) form.
      let refetchCompleted = false;
      server.use(
        http.get("/api/settings", () => {
          refetchCompleted = true;
          return HttpResponse.json(
            makeSettings({
              knowledge: { chunk_size: 2048, chunk_overlap: 50 },
              show_vlm_settings: false,
            }),
          );
        }),
      );

      await act(async () => {
        await queryClient.invalidateQueries({ queryKey: ["settings"] });
      });

      expect(refetchCompleted).toBe(true);
      // Because the form was clean, the resync must adopt the new server value
      // (2048) instead of leaving the stale 1024.
      await waitFor(() => {
        expect(
          screen.getByRole("spinbutton", { name: /chunk size/i }),
        ).toHaveValue(2048);
      });
    });

    it("background sync resumes after a successful save", async () => {
      renderSection();

      // Wait for initial load.
      const input = await screen.findByRole("spinbutton", {
        name: /chunk size/i,
      });
      expect(input).toHaveValue(1024);

      // User edits.
      fireEvent.change(input, { target: { value: "512" } });

      // Override handlers: POST succeeds, then GET returns a different server
      // value (999) to prove sync has resumed after the save.
      server.use(
        http.post("/api/settings", () =>
          HttpResponse.json({
            message: "ok",
            settings: makeSettings({
              knowledge: { chunk_size: 512, chunk_overlap: 50 },
              show_vlm_settings: false,
            }),
          }),
        ),
        http.get("/api/settings", () =>
          HttpResponse.json(
            makeSettings({
              knowledge: { chunk_size: 999, chunk_overlap: 50 },
              show_vlm_settings: false,
            }),
          ),
        ),
      );

      // Trigger the save.
      fireEvent.click(screen.getByRole("button", { name: /save changes/i }));

      // After the POST succeeds, userEdited resets to false.  The mutation's
      // own invalidateQueries then fires another GET, which returns 999.  The
      // sync effect (no longer blocked) must update the input.
      await waitFor(() => {
        expect(
          screen.getByRole("spinbutton", { name: /chunk size/i }),
        ).toHaveValue(999);
      });
    });
  });

  // ── Group 4b: Restore flow persists defaults immediately ──────────────────

  describe("restore flow", () => {
    it("persists the restored defaults to the server, leaving Save disabled", async () => {
      let restoredSettings: Record<string, unknown> | undefined;
      // Server state differs from DEFAULT_KNOWLEDGE_SETTINGS so restoring
      // produces a real diff to persist.
      // "flows:edit" isn't in the admin preset's permission list, so grant it
      // directly — otherwise RequirePermission hides the Restore flow button.
      renderSection(
        [],
        { chunk_size: 500, chunk_overlap: 50 },
        withAuth(authPresets.admin, {
          usersMe: { permissions: ["flows:edit"] },
        }),
      );

      const input = await screen.findByRole("spinbutton", {
        name: /chunk size/i,
      });
      expect(input).toHaveValue(500);

      // The server-sync effect settles a tick after the value appears, so
      // wait for it rather than asserting disabled against a transient render.
      await waitFor(() => {
        expect(
          screen.getByRole("button", { name: /save changes/i }),
        ).toBeDisabled();
      });

      server.use(
        http.post("/api/reset-flow/ingest", () => HttpResponse.json({})),
        http.post("/api/settings", async ({ request }) => {
          restoredSettings = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({
            message: "ok",
            settings: makeSettings({
              knowledge: { chunk_size: 1000, chunk_overlap: 200 },
              show_vlm_settings: false,
            }),
          });
        }),
        http.get("/api/settings", () =>
          HttpResponse.json(
            makeSettings({
              knowledge: { chunk_size: 1000, chunk_overlap: 200 },
              show_vlm_settings: false,
            }),
          ),
        ),
      );

      await userEvent.click(
        await screen.findByRole("button", { name: /restore flow/i }),
      );
      await userEvent.click(screen.getByRole("button", { name: /^restore$/i }));

      // Restore writes DEFAULT_KNOWLEDGE_SETTINGS.chunk_size (1000) locally
      // AND persists it to the server — a refresh right after restoring must
      // not lose it, so Save settles back to disabled without the user
      // clicking it.
      await waitFor(() => {
        expect(
          screen.getByRole("spinbutton", { name: /chunk size/i }),
        ).toHaveValue(1000);
      });
      expect(restoredSettings).toMatchObject({
        disable_ingest_with_langflow: false,
      });
      await waitFor(() => {
        expect(
          screen.getByRole("button", { name: /save changes/i }),
        ).toBeDisabled();
      });
    });
  });

  // ── Group 5: chunk steppers and toggle switches ───────────────────────────

  describe("chunk steppers", () => {
    it("increments and decrements chunk size via the stepper buttons", async () => {
      renderSection();

      const input = await screen.findByRole("spinbutton", {
        name: /chunk size/i,
      });
      expect(input).toHaveValue(1024);

      const [increaseSize] = screen.getAllByRole("button", {
        name: /increase value/i,
      });
      fireEvent.click(increaseSize);
      expect(input).toHaveValue(1025);

      const [decreaseSize] = screen.getAllByRole("button", {
        name: /decrease value/i,
      });
      fireEvent.click(decreaseSize);
      expect(input).toHaveValue(1024);
    });

    it("increments and decrements chunk overlap via the stepper buttons", async () => {
      renderSection();

      const overlapInput = await screen.findByRole("spinbutton", {
        name: /chunk overlap/i,
      });
      expect(overlapInput).toHaveValue(50);

      const [, increaseOverlap] = screen.getAllByRole("button", {
        name: /increase value/i,
      });
      fireEvent.click(increaseOverlap);
      expect(overlapInput).toHaveValue(51);

      const [, decreaseOverlap] = screen.getAllByRole("button", {
        name: /decrease value/i,
      });
      fireEvent.click(decreaseOverlap);
      expect(overlapInput).toHaveValue(50);
    });
  });

  describe("toggle switches", () => {
    it("moves the Langflow ingestion choice to Advanced and toggles document options", async () => {
      renderSection();

      await screen.findByRole("spinbutton", { name: /chunk size/i });

      const tableStructureSwitch = screen.getByRole("switch", {
        name: /table structure/i,
      });
      const ocrSwitch = screen.getByRole("switch", { name: /^ocr$/i });
      const pictureDescriptionsSwitch = screen.getByRole("switch", {
        name: /picture descriptions/i,
      });

      expect(
        screen.queryByRole("switch", { name: /disable langflow ingestion/i }),
      ).toBeNull();

      expect(tableStructureSwitch).toHaveAttribute("aria-checked", "true");
      fireEvent.click(tableStructureSwitch);
      expect(tableStructureSwitch).toHaveAttribute("aria-checked", "false");

      expect(ocrSwitch).toHaveAttribute("aria-checked", "false");
      fireEvent.click(ocrSwitch);
      expect(ocrSwitch).toHaveAttribute("aria-checked", "true");

      expect(pictureDescriptionsSwitch).toHaveAttribute(
        "aria-checked",
        "false",
      );
      fireEvent.click(pictureDescriptionsSwitch);
      expect(pictureDescriptionsSwitch).toHaveAttribute("aria-checked", "true");
    });
  });
});

describe("IngestSettingsSection OCR languages", () => {
  it("shows English last when an existing selection was saved English-first", async () => {
    renderWithProviders(<IngestionTab />, {
      providers: ["tooltip", "auth", "brand", "unsavedChanges"],
      handlers: [
        http.get("/api/settings", () =>
          HttpResponse.json(
            makeSettings({
              knowledge: { ocr: true, ocr_languages: ["en", "ja"] },
            }),
          ),
        ),
        http.get("/api/models/catalog", () =>
          HttpResponse.json({ providers: [] }),
        ),
        http.get("/api/models/providers", () => HttpResponse.json({})),
      ],
    });

    await userEvent.click(
      await screen.findByRole("button", { name: /advanced ocr settings/i }),
    );
    expect(await screen.findByText("Japanese, English")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /save changes/i }),
    ).toBeDisabled();
  });

  it("saves a newly added Japanese selection before English", async () => {
    const save = vi.fn(() => HttpResponse.json({}));
    renderWithProviders(<IngestionTab />, {
      providers: ["tooltip", "auth", "brand", "unsavedChanges"],
      handlers: [
        http.get("/api/settings", () =>
          HttpResponse.json(
            makeSettings({
              knowledge: { ocr: true, ocr_languages: ["en"] },
            }),
          ),
        ),
        http.get("/api/models/catalog", () =>
          HttpResponse.json({ providers: [] }),
        ),
        http.get("/api/models/providers", () => HttpResponse.json({})),
        http.post("/api/settings", async ({ request }) => {
          const body = await request.json();
          expect(body).toMatchObject({ ocr_languages: ["ja", "en"] });
          return save();
        }),
      ],
    });

    await userEvent.click(
      await screen.findByRole("button", { name: /advanced ocr settings/i }),
    );
    await userEvent.click(await screen.findByText("English"));
    await userEvent.click(await screen.findByText("Japanese"));
    expect(await screen.findByText("Japanese, English")).toBeInTheDocument();

    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );
    expect(save).toHaveBeenCalledOnce();
  });
});

describe("IngestSettingsSection VLM settings", () => {
  it("sits inside the toggle card and saves edits to every advanced field", async () => {
    let savedBody: Record<string, unknown> | undefined;
    renderWithProviders(<IngestionTab />, {
      providers: ["tooltip", "auth", "brand", "unsavedChanges"],
      handlers: [
        http.get("/api/settings", () =>
          HttpResponse.json(
            makeSettings({
              knowledge: {
                picture_descriptions: true,
                vlm_enabled: true,
                vlm_provider: "watsonx",
                vlm_model: "granite-vision",
                vlm_prompt: "Describe the page.",
                vlm_response_format: "markdown",
                vlm_max_tokens: 5000,
                vlm_concurrency: 4,
                vlm_timeout: 120,
                vlm_watsonx_api_version: "2025-01-01",
              },
            }),
          ),
        ),
        http.get("/api/models/catalog", () =>
          HttpResponse.json({ providers: [] }),
        ),
        http.get("/api/models/providers", () => HttpResponse.json({})),
        http.post("/api/settings", async ({ request }) => {
          savedBody = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ message: "ok", settings: makeSettings() });
        }),
      ],
    });

    const trigger = await screen.findByRole("button", {
      name: /advanced vision model \(vlm\) settings/i,
    });
    // The VLM panel belongs to the Picture Descriptions row, inside the same
    // card as the other ingest toggles.
    const pictureGroup = screen.getByRole("group", {
      name: /picture descriptions/i,
    });
    expect(pictureGroup).toContainElement(trigger);

    await userEvent.click(trigger);

    const apiVersion = await screen.findByRole("textbox", {
      name: /watsonx api version/i,
    });
    fireEvent.change(apiVersion, { target: { value: "2025-06-01" } });
    fireEvent.change(screen.getByRole("textbox", { name: /^prompt/i }), {
      target: { value: "Caption every figure." },
    });
    fireEvent.change(
      screen.getByRole("spinbutton", { name: /max tokens per page/i }),
      { target: { value: "2000" } },
    );
    fireEvent.change(screen.getByRole("spinbutton", { name: /concurrency/i }), {
      target: { value: "2" },
    });
    fireEvent.change(screen.getByRole("spinbutton", { name: /api timeout/i }), {
      target: { value: "60" },
    });

    await userEvent.click(
      screen.getByRole("combobox", { name: /response format/i }),
    );
    await userEvent.click(await screen.findByRole("option", { name: "HTML" }));

    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );

    await waitFor(() => expect(savedBody).toBeDefined());
    expect(savedBody).toMatchObject({
      vlm_provider: "watsonx",
      vlm_model: "granite-vision",
      vlm_watsonx_api_version: "2025-06-01",
      vlm_prompt: "Caption every figure.",
      vlm_response_format: "html",
      vlm_max_tokens: 2000,
      vlm_concurrency: 2,
      vlm_timeout: 60,
    });
  });
});

describe("IngestSettingsSection Docling default VLM", () => {
  function renderWithVlm(
    knowledge: Record<string, unknown>,
    extraHandlers: RequestHandler[] = [],
  ) {
    return renderWithProviders(<IngestionTab />, {
      providers: ["tooltip", "auth", "unsavedChanges"],
      auth: authPresets.admin,
      handlers: [
        http.get("/api/settings", () =>
          HttpResponse.json(
            makeSettings({
              knowledge: { chunk_size: 1024, chunk_overlap: 50, ...knowledge },
              show_vlm_settings: true,
            }),
          ),
        ),
        http.get("/api/models/catalog", () =>
          HttpResponse.json({ providers: [] }),
        ),
        http.get("/api/models/providers", () => HttpResponse.json({})),
        ...extraHandlers,
      ],
    });
  }

  async function openVlmSettings() {
    await userEvent.click(
      await screen.findByRole("button", {
        name: /advanced vision model \(vlm\) settings/i,
      }),
    );
    return screen.findByRole("combobox", { name: /vision model/i });
  }

  it("selects the Docling default when no VLM model is saved", async () => {
    renderWithVlm({ picture_descriptions: true, vlm_model: "" });

    const selector = await openVlmSettings();
    expect(selector).toHaveTextContent(
      "Docling default (SmolVLM-256M-Instruct)",
    );
    expect(screen.getByRole("textbox", { name: /prompt/i })).toBeDisabled();
    expect(
      screen.getByText(/docling uses its own prompt and settings/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /save changes/i }),
    ).toBeDisabled();
  });

  it("keeps a saved provider model", async () => {
    renderWithVlm({
      picture_descriptions: true,
      vlm_enabled: true,
      vlm_provider: "openai",
      vlm_model: "gpt-4o",
    });

    const selector = await openVlmSettings();
    await waitFor(() => expect(selector).toHaveTextContent("gpt-4o"));
    expect(selector).not.toHaveTextContent("Docling default");
    expect(screen.getByRole("textbox", { name: /prompt/i })).toBeEnabled();
  });

  it("shows the Docling default when picture descriptions are on but VLM is off", async () => {
    renderWithVlm({
      picture_descriptions: true,
      vlm_enabled: false,
      vlm_provider: "openai",
      vlm_model: "gpt-4o",
    });

    const selector = await openVlmSettings();
    expect(selector).toHaveTextContent("Docling default");
  });

  it("saves the Docling default as vlm_enabled false with no model", async () => {
    let body: Record<string, unknown> | undefined;
    renderWithVlm(
      {
        picture_descriptions: true,
        vlm_enabled: true,
        vlm_provider: "openai",
        vlm_model: "gpt-4o",
      },
      [
        http.post("/api/settings", async ({ request }) => {
          body = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ message: "ok", settings: makeSettings() });
        }),
      ],
    );

    const selector = await openVlmSettings();
    await waitFor(() => expect(selector).toHaveTextContent("gpt-4o"));
    await userEvent.click(selector);
    await userEvent.click(
      await screen.findByRole("option", {
        name: "Docling default (SmolVLM-256M-Instruct)",
      }),
    );
    expect(selector).toHaveTextContent("Docling default");

    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );

    await waitFor(() => expect(body).toBeDefined());
    expect(body).toMatchObject({
      picture_descriptions: true,
      vlm_enabled: false,
    });
    expect(body).toMatchObject({ vlm_provider: "docling" });
    expect(body).not.toHaveProperty("vlm_model");
  });
  it("keeps the saved provider for a model the catalogue doesn't list", async () => {
    let body: Record<string, unknown> | undefined;
    renderWithVlm(
      {
        picture_descriptions: true,
        vlm_enabled: true,
        vlm_provider: "openai",
        vlm_model: "gpt-4o",
        vlm_prompt: "Describe the page.",
      },
      [
        http.post("/api/settings", async ({ request }) => {
          body = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json({ message: "ok", settings: makeSettings() });
        }),
      ],
    );

    const selector = await openVlmSettings();
    await waitFor(() => expect(selector).toHaveTextContent("gpt-4o"));
    fireEvent.change(screen.getByRole("textbox", { name: /^prompt/i }), {
      target: { value: "Caption every figure." },
    });
    await userEvent.click(
      screen.getByRole("button", { name: /save changes/i }),
    );

    await waitFor(() => expect(body).toBeDefined());
    expect(body).toMatchObject({
      vlm_enabled: true,
      vlm_provider: "openai",
      vlm_model: "gpt-4o",
    });
  });

  it("does not offer a typed model name under the Docling group", async () => {
    renderWithVlm({ picture_descriptions: true, vlm_model: "" });

    const selector = await openVlmSettings();
    await userEvent.click(selector);
    await userEvent.type(
      await screen.findByTestId("model-search-input"),
      "my-model",
    );

    // Neither the grouped row nor the ungrouped fallback (shown once every
    // group is filtered away) may offer the typed name under "docling".
    expect(
      screen.queryByRole("option", { name: "Use docling:my-model" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "my-model" }),
    ).not.toBeInTheDocument();
  });
});
