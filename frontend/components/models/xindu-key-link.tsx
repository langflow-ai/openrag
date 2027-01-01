import { ExternalLink } from "lucide-react";
import { useTranslations } from "next-intl";

export function XinduKeyLink() {
  const t = useTranslations("settings.apiKeys");
  return (
    <a
      href="https://xindu.xyz"
      target="_blank"
      rel="noopener noreferrer"
      className="inline-flex items-center gap-1 text-sm text-primary underline underline-offset-4"
    >
      {t("getLinkLabel")}
      <ExternalLink aria-hidden="true" className="size-3.5" />
    </a>
  );
}
