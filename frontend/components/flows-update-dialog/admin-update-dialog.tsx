import { AlertCircle } from "lucide-react";
import { useTranslations } from "next-intl";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

interface AdminUpdateDialogProps {
  open: boolean;
  errorMessage: string | null;
  backupCustom: boolean;
  isOnboarding: boolean;
  isUpdating: boolean;
  isBusy: boolean;
  onClose: () => void;
  onBackupCustomChange: (checked: boolean) => void;
  onSkip: () => void;
  onUpdate: () => void;
}

export function AdminUpdateDialog({
  open,
  errorMessage,
  backupCustom,
  isOnboarding,
  isUpdating,
  isBusy,
  onClose,
  onBackupCustomChange,
  onSkip,
  onUpdate,
}: AdminUpdateDialogProps) {
  const t = useTranslations("app.flowsUpdate.admin");
  const tCommon = useTranslations("common");
  return (
    <Dialog open={open} onOpenChange={(nextOpen) => !nextOpen && onClose()}>
      <DialogContent className="sm:max-w-[540px]">
        <DialogHeader>
          <DialogTitle>{t("title")}</DialogTitle>
          <DialogDescription>{t("description")}</DialogDescription>
        </DialogHeader>

        <div className="space-y-4 py-2">
          {errorMessage && (
            <Alert variant="destructive">
              <AlertCircle className="h-4 w-4" />
              <AlertTitle>{t("failed")}</AlertTitle>
              <AlertDescription>{errorMessage}</AlertDescription>
            </Alert>
          )}

          <div className="space-y-3 text-sm text-muted-foreground leading-relaxed">
            <p>{t("customizationsRemoved")}</p>
            <p>{t("backupExplanation")}</p>
            <p>{t("backupNotRequired")}</p>
          </div>

          <div className="flex items-center space-x-2 pt-2">
            <Checkbox
              id="backup-custom"
              checked={backupCustom}
              onCheckedChange={(checked) => onBackupCustomChange(!!checked)}
            />
            <label
              htmlFor="backup-custom"
              className="text-sm font-medium leading-none peer-disabled:cursor-not-allowed peer-disabled:opacity-70 cursor-pointer"
            >
              {t("backupCheckbox")}
            </label>
          </div>
        </div>

        <DialogFooter>
          {!isOnboarding && (
            <Button variant="outline" onClick={onSkip} disabled={isBusy}>
              <div>{t("skip")}</div>
            </Button>
          )}
          <Button onClick={onUpdate} disabled={isBusy}>
            <div>{isUpdating ? tCommon("updating") : t("update")}</div>
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
