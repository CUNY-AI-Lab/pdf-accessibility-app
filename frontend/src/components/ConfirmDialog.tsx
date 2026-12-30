import { useEffect, useId, useRef } from "react";

interface ConfirmDialogProps {
  open: boolean;
  title: string;
  message: string;
  onConfirm: () => void;
  onCancel: () => void;
  confirmLabel?: string;
  cancelLabel?: string;
  confirmPending?: boolean;
  errorMessage?: string | null;
}

export default function ConfirmDialog({
  open,
  title,
  message,
  onConfirm,
  onCancel,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  confirmPending = false,
  errorMessage = null,
}: ConfirmDialogProps) {
  const titleId = useId();
  const messageId = useId();
  const dialogRef = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (open) {
      if (!dialog.open) {
        dialog.showModal();
      }
    } else {
      if (dialog.open) {
        dialog.close();
      }
    }
  }, [open]);

  const handleClose = () => {
    // The close event fires when the dialog is dismissed via Escape or .close(),
    // but later: by then the dialog may be open again, for another question.
    if (open && !dialogRef.current?.open && !confirmPending) onCancel();
  };

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      aria-describedby={messageId}
      onClose={handleClose}
      onCancel={(event) => {
        event.preventDefault();
        if (!confirmPending) onCancel();
      }}
      className="m-auto w-[calc(100%-2rem)] max-w-sm rounded-2xl border border-line bg-surface p-0 shadow-raised backdrop:bg-heading/40"
    >
      <div className="p-6">
        <h2 id={titleId} className="text-lg mb-2">{title}</h2>
        <p id={messageId} className="text-sm text-ink-muted wrap-anywhere">{message}</p>
        {errorMessage && (
          <p role="alert" className="mt-4 rounded-lg border border-error/40 bg-error-light px-3 py-2 text-sm text-error">
            {errorMessage}
          </p>
        )}
      </div>
      <div className="flex justify-end gap-3 px-6 pb-6">
        {/* Not `disabled` while waiting: that would drop focus out of the dialog. */}
        <button
          type="button"
          onClick={() => { if (!confirmPending) onCancel(); }}
          aria-disabled={confirmPending}
          className="btn btn-secondary"
        >
          {cancelLabel}
        </button>
        <button
          type="button"
          onClick={() => { if (!confirmPending) onConfirm(); }}
          aria-disabled={confirmPending}
          className="btn btn-danger"
        >
          {confirmPending ? `${confirmLabel}...` : confirmLabel}
        </button>
      </div>
    </dialog>
  );
}
