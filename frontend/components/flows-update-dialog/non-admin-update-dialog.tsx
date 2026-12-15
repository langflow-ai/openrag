import { AlertTriangle } from "lucide-react";
import { useTranslations } from "next-intl";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

interface NonAdminUpdateDialogProps {
  open: boolean;
  onClose: () => void;
  onDismiss: () => void;
}

export function NonAdminUpdateDialog({
  open,
  onClose,
  onDismiss,
}: NonAdminUpdateDialogProps) {
  const t = useTranslations("app.flowsUpdate.nonAdmin");
  return (
    <Dialog open={open} onOpenChange={(nextOpen) => !nextOpen && onClose()}>
      <DialogContent className="sm:max-w-[540px]">
        <DialogHeader>
          <DialogTitle>{t("title")}</DialogTitle>
          <DialogDescription>{t("description")}</DialogDescription>
        </DialogHeader>

        <div className="space-y-4 py-2">
          <Alert>
            <AlertTriangle className="h-4 w-4" />
            <AlertTitle>{t("alertTitle")}</AlertTitle>
            <AlertDescription className="text-muted-foreground leading-relaxed">
              {t("alertDescription")}
            </AlertDescription>
          </Alert>
        </div>

        <DialogFooter>
          <Button onClick={onDismiss}>
            <div>{t("understood")}</div>
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
