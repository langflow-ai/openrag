import { useTranslations } from "next-intl";
import { describe, expect, it } from "vitest";
import { renderWithProviders, screen } from "@/test-utils/render";

function Connectors() {
  const t = useTranslations("settings.nav");
  return <span>{t("connectors")}</span>;
}

// Declared but never called: it exists only so `npm run typecheck` fails if
// message keys stop being typed from en.json.
function UnknownKeyIsATypeError() {
  const t = useTranslations("settings.nav");
  // @ts-expect-error unknown key
  return <span>{t("doesNotExist")}</span>;
}
void UnknownKeyIsATypeError;

describe("typed message keys", () => {
  it("renders English copy through the test provider", () => {
    renderWithProviders(<Connectors />);
    expect(screen.getByText("Connectors")).toBeInTheDocument();
  });
});
