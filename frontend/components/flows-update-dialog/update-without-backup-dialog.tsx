import { useTranslations } from "next-intl";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

interface UpdateWithoutBackupDialogProps {
  open: boolean;
  isUpdating: boolean;
  isUpdatingWithBackup: boolean | null;
  onOpenChange: (open: boolean) => void;
  onBackupAndUpdate: () => void;
  onContinueWithoutBackup: () => void;
}

export function UpdateWithoutBackupDialog({
  open,
  isUpdating,
  isUpdatingWithBackup,
  onOpenChange,
  onBackupAndUpdate,
  onContinueWithoutBackup,
}: UpdateWithoutBackupDialogProps) {
  const t = useTranslations("app.flowsUpdate.withoutBackup");
  const tCommon = useTranslations("common");
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-[540px]">
        <DialogHeader>
          <DialogTitle>{t("title")}</DialogTitle>
          <DialogDescription className="sr-only">
            {t("description")}
          </DialogDescription>
        </DialogHeader>

        <div className="py-2 text-sm text-muted-foreground leading-relaxed">
          <p>{t("warning")}</p>
        </div>

        <DialogFooter>
          <Button onClick={onBackupAndUpdate} disabled={isUpdating}>
            <div>
              {isUpdating && isUpdatingWithBackup
                ? tCommon("updating")
                : t("backUp")}
            </div>
          </Button>
          <Button
            variant="outline"
            onClick={onContinueWithoutBackup}
            disabled={isUpdating}
          >
            <div>
              {isUpdating && isUpdatingWithBackup === false
                ? tCommon("updating")
                : t("continue")}
            </div>
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
