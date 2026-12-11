import { useTranslations } from "next-intl";

/**
 * Bulleted list of the files a delete will remove, with "… and N more
 * documents" once there are more than `maxVisible`. A component rather than a
 * plain function because it shows translated text.
 */
export function FilesToDeleteList({
  files,
  maxVisible = 5,
}: {
  files: Array<{ filename: string }>;
  maxVisible?: number;
}) {
  const t = useTranslations("app.filesToDelete");
  const visibleFiles = files.slice(0, maxVisible);
  const remainingCount = files.length - maxVisible;
  return (
    <ul className="list-disc pl-5">
      {visibleFiles.map((file) => (
        <li key={file.filename} className="my-2" title={file.filename}>
          <p className="overflow-hidden text-ellipsis whitespace-nowrap max-w-[200px]">
            {file.filename}
          </p>
        </li>
      ))}
      {remainingCount > 0 && <li>{t("more", { count: remainingCount })}</li>}
    </ul>
  );
}
