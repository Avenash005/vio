import { useState, type ReactNode } from "react";
import { ShieldAlert, X } from "lucide-react";
import { Button } from "./Button";

interface ConfirmModalProps {
  open: boolean;
  title: string;
  description: string;
  confirmLabel?: string;
  danger?: boolean;
  requireApproverInput?: boolean;
  onConfirm: (approver: string) => void;
  onCancel: () => void;
  children?: ReactNode;
}

export function ConfirmModal({
  open,
  title,
  description,
  confirmLabel = "Confirm",
  danger = false,
  requireApproverInput = false,
  onConfirm,
  onCancel,
  children,
}: ConfirmModalProps) {
  const [approver, setApprover] = useState("principal_engineer");

  if (!open) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={title}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm"
    >
      <div className="w-full max-w-md rounded-xl border border-charcoal-700 bg-charcoal-900 p-5 shadow-xl">
        <div className="mb-3 flex items-start justify-between gap-2">
          <div className="flex items-center gap-2">
            <ShieldAlert className={`h-5 w-5 ${danger ? "text-rose-400" : "text-violetstar-400"}`} />
            <h3 className="text-base font-semibold text-slate-100">{title}</h3>
          </div>
          <button
            type="button"
            aria-label="Close dialog"
            onClick={onCancel}
            className="rounded p-1 text-slate-400 hover:bg-charcoal-800 hover:text-slate-200"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <p className="text-sm text-slate-300">{description}</p>
        {children && <div className="mt-3">{children}</div>}
        {requireApproverInput && (
          <label className="mt-4 block text-xs font-medium text-slate-300">
            Approver Identity
            <input
              type="text"
              value={approver}
              onChange={(e) => setApprover(e.target.value)}
              placeholder="e.g. principal_engineer"
              className="mt-1.5 w-full rounded-lg border border-charcoal-700 bg-charcoal-950 px-3 py-2 text-sm text-slate-100 focus:border-violetstar-500 focus:outline-none"
            />
          </label>
        )}
        <div className="mt-5 flex justify-end gap-2">
          <Button variant="secondary" onClick={onCancel}>
            Cancel
          </Button>
          <Button
            variant={danger ? "danger" : "primary"}
            disabled={requireApproverInput && !approver.trim()}
            onClick={() => onConfirm(approver.trim() || "user")}
          >
            {confirmLabel}
          </Button>
        </div>
      </div>
    </div>
  );
}
