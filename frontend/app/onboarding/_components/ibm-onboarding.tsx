import { useTranslations } from "next-intl";
import type { Dispatch, SetStateAction } from "react";
import { useState } from "react";
import IBMLogo from "@/components/icons/ibm-logo";
import { LabelInput } from "@/components/label-input";
import { LabelWrapper } from "@/components/label-wrapper";
import { ModelSelector } from "@/components/models/model-selector";
import { Switch } from "@/components/ui/switch";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { useDebouncedValue } from "@/lib/debounce";
import type { OnboardingVariables } from "../../api/mutations/useOnboardingMutation";
import { useGetIBMModelsQuery } from "../../api/queries/useGetModelsQuery";
import { useModelSelection } from "../_hooks/useModelSelection";
import { useUpdateSettings } from "../_hooks/useUpdateSettings";
import { AdvancedOnboarding } from "./advanced";

export function IBMOnboarding({
  isEmbedding = false,
  setSettings,
  alreadyConfigured = false,
  existingEndpoint,
  existingProjectId,
  hasEnvApiKey = false,
}: {
  isEmbedding?: boolean;
  setSettings: Dispatch<SetStateAction<OnboardingVariables>>;
  alreadyConfigured?: boolean;
  existingEndpoint?: string;
  existingProjectId?: string;
  hasEnvApiKey?: boolean;
}) {
  const t = useTranslations("onboarding");
  const [endpoint, setEndpoint] = useState(
    alreadyConfigured
      ? ""
      : existingEndpoint || "https://us-south.ml.cloud.ibm.com",
  );
  const [apiKey, setApiKey] = useState("");
  const [getFromEnv, setGetFromEnv] = useState(
    hasEnvApiKey && !alreadyConfigured,
  );
  const [projectId, setProjectId] = useState(
    alreadyConfigured ? "" : existingProjectId || "",
  );

  const options = [
    {
      value: "https://us-south.ml.cloud.ibm.com",
      label: "https://us-south.ml.cloud.ibm.com",
      default: true,
    },
    {
      value: "https://eu-de.ml.cloud.ibm.com",
      label: "https://eu-de.ml.cloud.ibm.com",
      default: false,
    },
    {
      value: "https://eu-gb.ml.cloud.ibm.com",
      label: "https://eu-gb.ml.cloud.ibm.com",
      default: false,
    },
    {
      value: "https://au-syd.ml.cloud.ibm.com",
      label: "https://au-syd.ml.cloud.ibm.com",
      default: false,
    },
    {
      value: "https://jp-tok.ml.cloud.ibm.com",
      label: "https://jp-tok.ml.cloud.ibm.com",
      default: false,
    },
    {
      value: "https://ca-tor.ml.cloud.ibm.com",
      label: "https://ca-tor.ml.cloud.ibm.com",
      default: false,
    },
  ];
  const debouncedEndpoint = useDebouncedValue(endpoint, 500);
  const debouncedApiKey = useDebouncedValue(apiKey, 500);
  const debouncedProjectId = useDebouncedValue(projectId, 500);

  const {
    data: modelsData,
    isLoading: isLoadingModels,
    isFetching: isFetchingModels,
    error: modelsError,
  } = useGetIBMModelsQuery(
    {
      endpoint: getFromEnv
        ? existingEndpoint || debouncedEndpoint || undefined
        : debouncedEndpoint || undefined,
      apiKey: getFromEnv ? undefined : debouncedApiKey || undefined,
      projectId: getFromEnv
        ? existingProjectId || debouncedProjectId || undefined
        : debouncedProjectId || undefined,
      useEnvKey: getFromEnv,
    },
    {
      enabled: getFromEnv
        ? !!(existingEndpoint || debouncedEndpoint) &&
          !!(existingProjectId || debouncedProjectId)
        : (!!debouncedEndpoint && !!debouncedApiKey && !!debouncedProjectId) ||
          alreadyConfigured,
    },
  );

  const showModelsError =
    !!modelsError && !isLoadingModels && !isFetchingModels;

  const {
    languageModel,
    embeddingModel,
    setLanguageModel,
    setEmbeddingModel,
    languageModels,
    embeddingModels,
  } = useModelSelection(modelsData, isEmbedding);

  const handleGetFromEnvChange = (fromEnv: boolean) => {
    setGetFromEnv(fromEnv);
    if (fromEnv) {
      setApiKey("");
      setEndpoint(existingEndpoint || "https://us-south.ml.cloud.ibm.com");
      setProjectId(existingProjectId || "");
    }
    setEmbeddingModel?.("");
    setLanguageModel?.("");
  };

  useUpdateSettings(
    "watsonx",
    {
      endpoint: getFromEnv
        ? existingEndpoint || "https://us-south.ml.cloud.ibm.com"
        : endpoint,
      apiKey: getFromEnv || alreadyConfigured ? undefined : apiKey,
      clearApiKey: getFromEnv,
      projectId: getFromEnv ? existingProjectId || "" : projectId,
      languageModel,
      embeddingModel,
    },
    setSettings,
    isEmbedding,
  );

  return (
    <>
      <div className="space-y-4">
        <LabelWrapper
          label={t("endpoint")}
          helperText={t("endpointHelp")}
          id="api-endpoint"
          required
        >
          <div className="space-y-1">
            <ModelSelector
              options={alreadyConfigured ? [] : options}
              value={endpoint}
              custom
              onValueChange={
                alreadyConfigured || getFromEnv ? () => {} : setEndpoint
              }
              disabled={alreadyConfigured || getFromEnv}
              searchPlaceholder={t("endpointSearch")}
              noOptionsPlaceholder={
                alreadyConfigured ? t("endpointMask") : t("noEndpoints")
              }
              placeholder={t("selectEndpoint")}
            />
            {alreadyConfigured && (
              <p className="text-mmd text-muted-foreground">
                {t("reuseEndpoint")}
              </p>
            )}
            {getFromEnv && !alreadyConfigured && (
              <p className="text-mmd text-muted-foreground">
                {t("environmentEndpoint")}
              </p>
            )}
          </div>
        </LabelWrapper>

        <div className="space-y-1">
          <LabelInput
            label={t("project")}
            helperText={t("projectHelp")}
            id="project-id"
            required
            placeholder={
              alreadyConfigured ? t("projectMask") : t("projectExample")
            }
            value={projectId}
            onChange={(e) => setProjectId(e.target.value)}
            disabled={alreadyConfigured || getFromEnv}
          />
          {alreadyConfigured && (
            <p className="text-mmd text-muted-foreground">
              {t("reuseProject")}
            </p>
          )}
          {getFromEnv && !alreadyConfigured && (
            <p className="text-mmd text-muted-foreground">
              {t("environmentProject")}
            </p>
          )}
        </div>
        <LabelWrapper
          label={t("watsonxEnvironment")}
          id="get-api-key"
          description={t("reuseKey")}
          flex
        >
          <Tooltip>
            <TooltipTrigger asChild>
              <div>
                <Switch
                  checked={getFromEnv}
                  data-testid="get-from-env-switch"
                  onCheckedChange={handleGetFromEnvChange}
                  disabled={!hasEnvApiKey || alreadyConfigured}
                />
              </div>
            </TooltipTrigger>
            {!hasEnvApiKey && !alreadyConfigured && (
              <TooltipContent>{t("watsonxMissing")}</TooltipContent>
            )}
          </Tooltip>
        </LabelWrapper>
        {!getFromEnv && !alreadyConfigured && (
          <div className="space-y-1">
            <LabelInput
              label={t("watsonxKey")}
              helperText={t("watsonxHelp")}
              className={showModelsError ? "border-destructive!" : ""}
              id="api-key"
              type="password"
              required
              placeholder={t("apiKeyExample")}
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
            />
            {(isLoadingModels || isFetchingModels) && (
              <p className="text-mmd text-muted-foreground">
                {t("validating")}
              </p>
            )}
            {showModelsError && (
              <p className="text-mmd text-destructive">{modelsError.message}</p>
            )}
          </div>
        )}
        {alreadyConfigured && (
          <div className="space-y-1">
            <LabelInput
              label={t("watsonxKey")}
              helperText={t("watsonxHelp")}
              id="api-key"
              type="password"
              required
              placeholder={t("keyMask")}
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              disabled={true}
            />
            <p className="text-mmd text-muted-foreground">
              {t("reuseSelectedKey")}
            </p>
          </div>
        )}
        {getFromEnv && (isLoadingModels || isFetchingModels) && (
          <p className="text-mmd text-muted-foreground">
            {t("validatingConfiguration")}
          </p>
        )}
        {getFromEnv && showModelsError && (
          <p className="text-mmd text-accent-amber-foreground">
            {modelsError.message}
          </p>
        )}
      </div>
      <AdvancedOnboarding
        icon={<IBMLogo className="w-4 h-4" />}
        languageModels={languageModels}
        embeddingModels={embeddingModels}
        languageModel={languageModel}
        embeddingModel={embeddingModel}
        setLanguageModel={setLanguageModel}
        setEmbeddingModel={setEmbeddingModel}
      />
    </>
  );
}
