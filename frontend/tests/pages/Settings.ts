import { expect, Page } from "@playwright/test";
import type { ModelProvider } from "@/components/models/model-helpers";
import config from "../config/test.config";
import logger from "../utils/logger";

function escapeRegExp(str: string): string {
  return str.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export type SettingsTab =
  | "Connectors"
  | "Providers"
  | "Ingestion"
  | "Agent"
  | "Advanced"
  | "Connectors Permission";

export class Settings {
  // Locators - defined at class level for better maintainability
  private readonly settingsLink = () =>
    this.page.getByRole("link", { name: "Settings" });
  private readonly saveIngestSettingsButton = () =>
    this.page.getByTestId("ingest-save");
  private readonly settingsUpdatedToast = () =>
    this.page.getByText(/settings updated successfully/i).first();
  private readonly ingestSettingsSavedToast = () =>
    this.page.getByText(/ingest settings saved/i).first();
  private readonly pictureDescriptionsToggle = () =>
    this.page.getByRole("switch", { name: /picture descriptions/i });
  private readonly tableStructureToggle = () =>
    this.page.getByRole("switch", { name: /table structure/i });
  private readonly ocrToggle = () =>
    this.page.getByRole("switch", { name: /^ocr$/i });
  private readonly chunkSizeInput = () => this.page.getByLabel(/chunk size/i);
  private readonly chunkOverlapInput = () =>
    this.page.getByLabel(/chunk overlap/i);
  private readonly disableLangflowToggle = () =>
    this.page.getByRole("switch", { name: /^disable langflow$/i });
  private readonly advancedSettingsSavedToast = () =>
    this.page.getByText(/advanced settings updated/i).first();
  private readonly watsonxProjectIDInput = () =>
    this.page.locator("#project-id");
  private readonly apiKeyInput = () => this.page.locator("#api-key");
  private readonly providerApiKeyInput = () =>
    this.page.locator("#provider-field-api_key");
  private readonly watsonxEndPointCombobox = () =>
    this.page.getByRole("combobox");
  private readonly saveModelProviderButton = () =>
    this.page.getByRole("button", { name: "Save" });
  private readonly removeModelProviderButton = () =>
    this.page.getByRole("button", { name: "Remove" });
  private readonly removeAnywayButton = () =>
    this.page.getByRole("button", { name: /remove anyway/i });
  // The dialog's Remove button is also styled `.text-destructive`, so the old
  // selector matched it and made `successToast.or(errorMsg)` ambiguous under
  // Playwright strict mode. Target the error element itself.
  private readonly providerConnectionErrorMessage = () =>
    this.page
      .locator('[role="dialog"]')
      .getByTestId("provider-connection-error")
      .first();

  /**
   * Get locator for a provider's card.
   *
   * Card headings are not unique: IBM watsonx.ai and its on-prem variant use
   * the same visible name. The provider key is stable and uniquely identifies
   * the card without depending on presentation copy.
   * @param providerKey - Backend model-provider key
   * @returns Locator for the provider card
   */
  private getProviderCard(providerKey: ModelProvider) {
    return this.page.getByTestId(`model-provider-card-${providerKey}`);
  }

  /**
   * Get locator for configure button by provider name
   * @param providerKey - Backend model-provider key
   * @returns Locator for the configure button
   */
  private getConfigureButton(providerKey: ModelProvider) {
    return this.getProviderCard(providerKey).getByRole("button", {
      name: "Configure",
    });
  }

  /**
   * Get locator for setup heading by provider name
   * @param providerKey - Backend model-provider key
   * @returns Locator for the setup heading
   */
  private getSetupHeading(providerName: string) {
    return this.page.getByRole("heading", { name: providerName });
  }

  /**
   * Get locator for watsonx option by value
   * Uses data-testid for precise, strict-mode-safe matching
   * @param value - The option value (URL string)
   * @returns Locator for the option
   */
  private getWatsonxOption(value: string) {
    return this.page.getByTestId(`model-option-${value}`);
  }

  /**
   * Get locator for toast message by text
   * @param message - The toast message text
   * @returns Locator for the toast
   */
  private getToastByText(message: string) {
    return this.page
      .locator("[data-sonner-toast]")
      .locator("[data-title]", { hasText: message });
  }

  /**
   * Get locator for edit setup button by provider name
   * @param providerName - Name of the model provider
   * @returns Locator for the edit setup button
   */
  private getEditSetupButton(providerKey: ModelProvider) {
    return this.getProviderCard(providerKey).getByRole("button", {
      name: /edit setup|fix setup/i,
    });
  }

  /**
   * Get locator for remove config button
   * @returns Locator for the remove button in confirmation dialog
   */
  private getRemoveConfigButton() {
    return this.page
      .locator("div", { hasText: "Remove configuration?" })
      .getByRole("button", { name: "Remove" });
  }

  /**
   * Get locator for model dropdown by section name
   * @param section - The section name (e.g., "Language model", "Embedding model")
   * @returns Locator for the dropdown
   */
  private getModelDropdown(section: string) {
    // Target the field label so we don't match helper copy such as
    // "The embedding model saves as soon as you pick one".
    return this.page
      .locator("label")
      .filter({ hasText: new RegExp(`^${escapeRegExp(section)}`, "i") })
      .locator("..")
      .getByRole("combobox");
  }

  /**
   * Language model lives on Agent; embedding model lives on Ingestion.
   */
  private tabForModelSection(section: string): SettingsTab {
    return /embedding/i.test(section) ? "Ingestion" : "Agent";
  }

  /**
   * Get locator for focused search model input
   * @returns Locator for the search input
   */
  private getSearchModelInput() {
    let search = this.page.locator('[data-testid="model-search-input"]:focus');
    return search;
  }

  /**
   * Get locator for search model input (fallback)
   * @returns Locator for the search input
   */
  private getSearchModelInputFallback() {
    return this.page.locator('[data-testid="model-search-input"]').first();
  }

  /**
   * Get locator for model option by name
   * @param model - The model name
   * @returns Locator for the option
   */
  private getModelOption(model: string) {
    return this.page.getByRole("option", {
      name: new RegExp(`^${escapeRegExp(model)}$`),
    });
  }

  /**
   * Get locator for a settings tab by name
   * @param tabName - The tab name to locate
   * @returns Locator for the tab button
   */
  private getSettingsTab(tabName: SettingsTab) {
    return this.page.getByRole("tab", { name: tabName });
  }

  constructor(private page: Page) {}

  /**
   * Click a Settings page tab
   * @param tabName - The tab to click: 'Connectors' | 'Providers' | 'Ingestion' | 'Agent' | 'Connectors Permission'
   */
  async clickTab(tabName: SettingsTab) {
    logger.info(`Clicking Settings tab: ${tabName}`);
    await this.open();
    const tab = this.getSettingsTab(tabName);
    await expect(tab).toBeVisible({ timeout: 10000 });
    await tab.click();
    await expect(tab).toHaveAttribute("aria-selected", "true", {
      timeout: 10000,
    });
    logger.info(`Settings tab "${tabName}" is now active`);
  }

  async open() {
    // If already on the settings page, nothing to do
    if (this.page.url().includes("/settings")) {
      return;
    }
    // Navigate to settings
    const settingsLnk = this.settingsLink();
    await settingsLnk.click();
    // Wait for the settings tabs to appear (visible on all settings tabs)
    await expect(
      this.page.getByRole("tab", { name: "Connectors", exact: true }),
    ).toBeVisible({ timeout: 15000 });
  }

  async saveIngestSettings() {
    const saveButton = this.saveIngestSettingsButton();
    await this.page.waitForTimeout(500);
    await saveButton.scrollIntoViewIfNeeded();
    await this.page.waitForTimeout(500);
    await expect(saveButton).toBeVisible();
    // Allow up to 30s: enabling picture-descriptions makes the save button
    // wait until settings have loaded and a VLM model (Docling default unless
    // one is saved) is selected (vlmModelPending gate). 10s was too short on
    // slow CI runners.
    await expect(saveButton).toBeEnabled({ timeout: 30000 });
    await saveButton.click();
    await expect(this.ingestSettingsSavedToast()).toBeVisible({
      timeout: 120000,
    });
  }

  async setPictureDescriptions(enabled: boolean) {
    await this.clickTab("Ingestion");
    await this.page.waitForTimeout(500);
    const toggle = this.pictureDescriptionsToggle();
    await toggle.scrollIntoViewIfNeeded();
    const state = await toggle.getAttribute("data-state");
    const isChecked = state === "checked";
    await this.page.waitForTimeout(500);
    if (isChecked !== enabled) {
      await toggle.click();
      await this.saveIngestSettings();
    }
  }

  async setTableStructure(enabled: boolean) {
    await this.clickTab("Ingestion");
    await this.page.waitForTimeout(500);
    const toggle = this.tableStructureToggle();
    await toggle.scrollIntoViewIfNeeded();
    const state = await toggle.getAttribute("data-state");
    const isChecked = state === "checked";
    await this.page.waitForTimeout(500);
    if (isChecked !== enabled) {
      await toggle.click();
      await this.saveIngestSettings();
    }
  }

  async setOCR(enabled: boolean) {
    await this.clickTab("Ingestion");
    await this.page.waitForTimeout(500);
    const toggle = this.ocrToggle();
    await toggle.scrollIntoViewIfNeeded();
    const state = await toggle.getAttribute("data-state");
    const isChecked = state === "checked";
    await this.page.waitForTimeout(500);
    if (isChecked !== enabled) {
      await toggle.click();
      await this.saveIngestSettings();
    }
  }

  async setDisableLangflow(enabled: boolean) {
    await this.clickTab("Advanced");
    const toggle = this.disableLangflowToggle();
    await toggle.scrollIntoViewIfNeeded();
    const state = await toggle.getAttribute("data-state");
    const isChecked = state === "checked";
    if (isChecked !== enabled) {
      await toggle.click();
      await expect(this.advancedSettingsSavedToast()).toBeVisible({
        timeout: 10000,
      });
    }
  }

  /**
   * Select a language or embedding model. Opens Agent for language models
   * and Ingestion for embedding models.
   */
  async selectModel(section: string, model: string) {
    await this.clickTab(this.tabForModelSection(section));
    const dropdown = this.getModelDropdown(section);
    await dropdown.scrollIntoViewIfNeeded();
    const currentText = (await dropdown.textContent())?.toLowerCase() || "";
    if (currentText.includes(model.toLowerCase())) return;
    await dropdown.click();
    let search = this.getSearchModelInput();
    if ((await search.count()) === 0) {
      // fallback safety
      search = this.getSearchModelInputFallback();
    }
    await expect(search).toBeVisible({ timeout: 5000 });
    await search.fill(model);
    await this.page.waitForTimeout(2000);
    const option = this.getModelOption(model);
    await expect(option).toBeVisible({ timeout: 10000 });
    await option.waitFor({ state: "visible" });
    await option.click({ timeout: 5000 });
    await option.waitFor({ state: "detached" }).catch(() => {});
    await this.settingsUpdatedToast()
      .waitFor({ timeout: 20000 })
      .catch(() => {});
    // Wait for the app to settle after model change (especially embedding model triggers re-indexing)
    await this.page
      .waitForLoadState("networkidle", { timeout: 30000 })
      .catch(() => {});
    await this.page.waitForTimeout(15000); // Wait for background operations to run
  }

  /**
   * Update chunk size and overlap settings
   * @param chunkSize - Chunk size value (e.g., "500")
   * @param chunkOverlap - Chunk overlap value (e.g., "50")
   */
  async updateChunkSettings(chunkSize: string, chunkOverlap: string) {
    await this.clickTab("Ingestion");

    // Find and update chunk size input
    const chunkSizeInp = this.chunkSizeInput();
    await chunkSizeInp.scrollIntoViewIfNeeded();

    // Get current value to check if change is needed
    const currentChunkSize = await chunkSizeInp.inputValue();
    const currentChunkOverlap = await this.chunkOverlapInput().inputValue();

    // If values are already set, skip the update
    if (
      currentChunkSize === chunkSize &&
      currentChunkOverlap === chunkOverlap
    ) {
      logger.info(
        `Chunk settings already set to size=${chunkSize}, overlap=${chunkOverlap}. Skipping update.`,
      );
      return;
    }

    // Update chunk size
    await chunkSizeInp.scrollIntoViewIfNeeded();
    await chunkSizeInp.click();
    await this.page.waitForTimeout(500);
    await chunkSizeInp.fill(chunkSize);
    await this.page.waitForTimeout(500);
    await chunkSizeInp.blur();

    // Find and update chunk overlap input
    const chunkOverlapInp = this.chunkOverlapInput();
    await chunkOverlapInp.scrollIntoViewIfNeeded();
    await chunkOverlapInp.click();
    await this.page.waitForTimeout(500);
    await chunkOverlapInp.fill(chunkOverlap);
    await this.page.waitForTimeout(500);
    await chunkOverlapInp.blur();

    // Wait a moment for the form to detect changes
    await this.page.waitForTimeout(1000);

    // Save settings
    await this.saveIngestSettings();
  }

  /**
   * Configure IBM watsonx.ai model provider
   */
  async configureWatsonxai() {
    logger.info("Configuring watsonx.ai settings");
    const card = this.getProviderCard("watsonx");
    await expect(card).toBeVisible({ timeout: 15000 });
    const configureBtn = this.getConfigureButton("watsonx");
    const editBtn = this.getEditSetupButton("watsonx");
    // If Configure button is visible -> do setup
    if (await configureBtn.isVisible()) {
      await configureBtn.click();
      await expect(this.getSetupHeading("IBM watsonx.ai")).toBeVisible();
      const { url, projectId, apiKey } = config.watsonx;
      await this.watsonxEndPointCombobox().click();
      // Wait for the dropdown to open by polling until any option appears
      await this.page.waitForSelector('[role="option"]', {
        state: "visible",
        timeout: 15000,
      });
      const option = this.getWatsonxOption(url);
      await expect(option).toBeVisible({ timeout: 10000 });
      await option.click();
      await this.watsonxProjectIDInput().fill(projectId);
      await this.apiKeyInput().fill(apiKey);
      await this.saveModelProviderButton().click();
      await this.awaitProviderConfigResult(
        "Watsonx.ai",
        "IBM watsonx.ai successfully configured",
      );
      logger.info("Watsonx.ai configuration completed");
      await expect(editBtn).toBeEnabled();
    }
    // Else if already configured -> skip setup (or reconfigure if in Fix Setup state)
    else if (await editBtn.isVisible()) {
      const btnText = await editBtn.innerText();
      if (/fix setup/i.test(btnText)) {
        logger.info("Watsonx.ai is in Fix Setup state. Reconfiguring...");
        await editBtn.click();
        await expect(this.getSetupHeading("IBM watsonx.ai")).toBeVisible();
        const { url, projectId, apiKey } = config.watsonx;
        await this.watsonxEndPointCombobox().click();
        await this.page.waitForSelector('[role="option"]', {
          state: "visible",
          timeout: 15000,
        });
        const option = this.getWatsonxOption(url);
        await expect(option).toBeVisible({ timeout: 10000 });
        await option.click();
        await this.watsonxProjectIDInput().fill(projectId);
        await this.apiKeyInput().fill(apiKey);
        await this.saveModelProviderButton().click();
        await this.awaitProviderConfigResult(
          "Watsonx.ai",
          "IBM watsonx.ai successfully configured",
        );
        logger.info("Watsonx.ai configuration completed");
        await expect(editBtn).toBeEnabled();
      } else {
        logger.info("Watsonx.ai already configured. Skipping setup.");
        await expect(editBtn).toBeEnabled();
      }
    }
    // Neither found
    else {
      throw new Error("Neither Configure nor Edit Setup button is visible");
    }
  }

  /**
   * Wait for a provider dialog to report success or a connection error.
   *
   * Racing two locators with `.or()` fails under strict mode as soon as either
   * side matches more than one node, so poll the two outcomes explicitly.
   */
  private async awaitProviderConfigResult(
    provider: string,
    successText: string,
  ) {
    const successToast = this.getToastByText(successText);
    const errorMsg = this.providerConnectionErrorMessage();

    await expect
      .poll(
        async () => {
          if (await errorMsg.isVisible().catch(() => false)) return "error";
          if (await successToast.isVisible().catch(() => false))
            return "success";
          return "pending";
        },
        { timeout: 30000 },
      )
      .not.toBe("pending");

    if (await errorMsg.isVisible().catch(() => false)) {
      throw new Error(
        `${provider} configuration failed: ${await errorMsg.textContent()}`,
      );
    }
  }

  /**
   * Remove model provider configuration
   */
  async removeModelProviderSetup(
    providerKey: ModelProvider,
    providerName: string,
  ) {
    const card = this.getProviderCard(providerKey);
    await expect(card).toBeVisible({ timeout: 15000 });
    const editButton = this.getEditSetupButton(providerKey);
    const configureButton = this.getConfigureButton(providerKey);
    // If already configured (Edit Setup / Fix Setup visible)
    if (await editButton.isVisible()) {
      logger.info(`${providerName} is configured. Removing setup...`);
      await editButton.click();
      await this.removeModelProviderButton().click();
      await this.getRemoveConfigButton().click();

      const successToast = this.getToastByText(
        `${providerName} configuration removed`,
      );
      const removeAnywayBtn = this.removeAnywayButton();

      let outcome = "pending";
      await expect
        .poll(
          async () => {
            if (await removeAnywayBtn.isVisible().catch(() => false)) {
              outcome = "remove_anyway";
            } else if (await successToast.isVisible().catch(() => false)) {
              outcome = "success";
            } else {
              outcome = "pending";
            }
            return outcome;
          },
          { timeout: 15000 },
        )
        .not.toBe("pending");

      if (outcome === "remove_anyway") {
        logger.info("Remove Anyway button is displayed. Clicking it.");
        await removeAnywayBtn.click();
      }
      await expect(successToast).toBeVisible({ timeout: 15000 });

      await this.page.waitForTimeout(1000);
    }
    // If not configured
    else if (await configureButton.isVisible()) {
      logger.info(`${providerName} is not configured. Skipping removal.`);
    }
    // Unexpected state
    else {
      throw new Error(
        `No Configure/Edit Setup button found for ${providerName}`,
      );
    }
  }

  /**
   * Click the 'Remove Anyway' button if it is displayed.
   * This button appears when removing a provider that has embedded documents,
   * as a secondary confirmation to proceed with removal.
   */
  async clickRemoveAnywayIfDisplayed() {
    const btn = this.removeAnywayButton();
    const isVisible = await btn
      .waitFor({ state: "visible", timeout: 15000 })
      .then(() => true)
      .catch(() => false);
    if (isVisible) {
      logger.info("Remove Anyway button is displayed. Clicking it.");
      await btn.click();
    } else {
      logger.info("Remove Anyway button is not displayed. Skipping.");
    }
  }

  /**
   * Configure Openai model provider
   */
  async configureOpenAPI() {
    logger.info("Configuring Openai settings");
    const card = this.getProviderCard("openai");
    await expect(card).toBeVisible({ timeout: 15000 });
    const configureBtn = this.getConfigureButton("openai");
    const editBtn = this.getEditSetupButton("openai");

    // If Configure button is visible -> do setup
    if (await configureBtn.isVisible()) {
      await configureBtn.click();
      await expect(this.getSetupHeading("OpenAI")).toBeVisible();
      const apiKey = config.openaiApiKey;
      await this.apiKeyInput().fill(apiKey);
      await this.saveModelProviderButton().click();
      await this.awaitProviderConfigResult(
        "OpenAI",
        "OpenAI successfully configured",
      );
      logger.info("OpenAI configuration completed");
      await expect(editBtn).toBeEnabled();
    }
    // Else if already configured -> skip setup (or reconfigure if in Fix Setup state)
    else if (await editBtn.isVisible()) {
      const btnText = await editBtn.innerText();
      if (/fix setup/i.test(btnText)) {
        logger.info("OpenAI is in Fix Setup state. Reconfiguring...");
        await editBtn.click();
        await expect(this.getSetupHeading("OpenAI")).toBeVisible();
        const apiKey = config.openaiApiKey;
        await this.apiKeyInput().fill(apiKey);
        await this.saveModelProviderButton().click();
        await this.awaitProviderConfigResult(
          "OpenAI",
          "OpenAI successfully configured",
        );
        logger.info("OpenAI configuration completed");
        await expect(editBtn).toBeEnabled();
      } else {
        logger.info("OpenAI already configured. Skipping setup.");
        await expect(editBtn).toBeEnabled();
      }
    }
    // Neither found
    else {
      throw new Error(
        "Neither Configure nor Edit Setup button is visible for OpenAI",
      );
    }
  }

  /**
   * Configure Azure OpenAI model provider
   */
  async configureAzureOpenAI() {
    logger.info("Configuring Azure OpenAI settings");
    const card = this.getProviderCard("azure");
    await expect(card).toBeVisible({ timeout: 15000 });
    const configureBtn = this.getConfigureButton("azure");
    const editBtn = this.getEditSetupButton("azure");

    if (await configureBtn.isVisible()) {
      await configureBtn.click();
      await expect(this.getSetupHeading("Azure OpenAI")).toBeVisible();
      const apiKey = config.azure.apiKey;
      const endpoint = config.azure.endpoint;
      if (endpoint) {
        const endpointInput = this.page
          .locator('input[id*="endpoint"], input[id*="api_base"]')
          .first();
        if (await endpointInput.isVisible()) {
          await endpointInput.fill(endpoint);
        }
      }
      if (apiKey) {
        const apiKeyInput = this.providerApiKeyInput();
        await expect(apiKeyInput).toBeVisible();
        await apiKeyInput.fill(apiKey);
      }
      await this.saveModelProviderButton().click();
      await this.awaitProviderConfigResult(
        "Azure OpenAI",
        "Azure OpenAI successfully configured",
      );
      logger.info("Azure OpenAI configuration completed");
      await expect(editBtn).toBeEnabled();
    } else if (await editBtn.isVisible()) {
      const btnText = await editBtn.innerText();
      if (/fix setup/i.test(btnText)) {
        logger.info("Azure OpenAI is in Fix Setup state. Reconfiguring...");
        await editBtn.click();
        await expect(this.getSetupHeading("Azure OpenAI")).toBeVisible();
        const apiKey = config.azure.apiKey;
        const endpoint = config.azure.endpoint;
        if (endpoint) {
          const endpointInput = this.page
            .locator('input[id*="endpoint"], input[id*="api_base"]')
            .first();
          if (await endpointInput.isVisible()) {
            await endpointInput.fill(endpoint);
          }
        }
        if (apiKey) {
          const apiKeyInput = this.providerApiKeyInput();
          await expect(apiKeyInput).toBeVisible();
          await apiKeyInput.fill(apiKey);
        }
        await this.saveModelProviderButton().click();
        await this.awaitProviderConfigResult(
          "Azure OpenAI",
          "Azure OpenAI successfully configured",
        );
        logger.info("Azure OpenAI configuration completed");
        await expect(editBtn).toBeEnabled();
      } else {
        logger.info("Azure OpenAI already configured. Skipping setup.");
        await expect(editBtn).toBeEnabled();
      }
    } else {
      throw new Error(
        "Neither Configure nor Edit Setup button is visible for Azure OpenAI",
      );
    }
  }

  /**
   * Configure IBM watsonx.ai model provider with invalid credentials
   */
  async configureWatsonxaiInvalidCredentials(
    url: string,
    projectId: string,
    apiKey: string,
  ) {
    logger.info("Configuring watsonx.ai settings with invalid credentials");
    const card = this.getProviderCard("watsonx");
    await expect(card).toBeVisible({ timeout: 15000 });
    const configureBtn = this.getConfigureButton("watsonx");
    const editBtn = this.getEditSetupButton("watsonx");

    if (await configureBtn.isVisible()) {
      await configureBtn.click();
    } else if (await editBtn.isVisible()) {
      await editBtn.click();
    } else {
      throw new Error(
        "Neither Configure nor Edit Setup button is visible for watsonx",
      );
    }

    await expect(this.getSetupHeading("IBM watsonx.ai")).toBeVisible();
    await this.watsonxEndPointCombobox().click();
    // Wait for the dropdown to open by polling until any option appears
    await this.page.waitForSelector('[role="option"]', {
      state: "visible",
      timeout: 15000,
    });
    const option = this.getWatsonxOption(url);
    await expect(option).toBeVisible({ timeout: 10000 });
    await option.click();
    await this.watsonxProjectIDInput().fill(projectId);
    await this.apiKeyInput().fill(apiKey);
    await this.saveModelProviderButton().click();
    logger.info(
      "Verify that watsonx.ai configuration failed due to invalid credentials",
    );
    await expect(this.providerConnectionErrorMessage()).toBeVisible({
      timeout: 30000,
    });
  }
}
