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

interface SkipUpdateConfirmDialogProps {
  open: boolean;
  isBusy: boolean;
  isDismissing: boolean;
  onOpenChange: (open: boolean) => void;
  onUpdate: () => void;
  onDismiss: () => void;
}

export function SkipUpdateConfirmDialog({
  open,
  isBusy,
  isDismissing,
  onOpenChange,
  onUpdate,
  onDismiss,
}: SkipUpdateConfirmDialogProps) {
  const t = useTranslations("app.flowsUpdate.skipConfirm");
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-[540px]">
        <DialogHeader>
          <DialogTitle>{t("title")}</DialogTitle>
          <DialogDescription className="sr-only">
            {t("description")}
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-3 py-2 text-sm text-muted-foreground leading-relaxed">
          <p>{t("latestVersion")}</p>
          <p>{t("incompatible")}</p>
        </div>

        <DialogFooter>
          <Button onClick={onUpdate} disabled={isBusy}>
            <div>{t("update")}</div>
          </Button>
          <Button variant="outline" onClick={onDismiss} disabled={isBusy}>
            <div>{isDismissing ? t("skipping") : t("skip")}</div>
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
