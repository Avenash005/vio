import type { ReactNode } from "react";

export type BadgeTone = "neutral" | "violet" | "success" | "warning" | "danger" | "info";

const TONE_CLASSES: Record<BadgeTone, string> = {
  neutral: "border-charcoal-700 bg-charcoal-800 text-slate-300",
  violet: "border-violetstar-600/40 bg-violetstar-600/15 text-violetstar-400",
  success: "border-emerald-500/30 bg-emerald-500/10 text-emerald-300",
  warning: "border-amber-500/30 bg-amber-500/10 text-amber-300",
  danger: "border-rose-500/30 bg-rose-500/10 text-rose-300",
  info: "border-sky-500/30 bg-sky-500/10 text-sky-300",
};

interface BadgeProps {
  tone?: BadgeTone;
  children: ReactNode;
  className?: string;
}

export function Badge({ tone = "neutral", children, className = "" }: BadgeProps) {
  return (
    <span
      className={`inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-xs font-medium ${TONE_CLASSES[tone]} ${className}`}
    >
      {children}
    </span>
  );
}

export function statusToTone(status: string): BadgeTone {
  const s = status.toUpperCase();
  if (s === "OK" || s === "HEALTHY" || s === "COMPLETED" || s === "SUCCEEDED" || s === "CONNECTED" || s === "APPROVED") {
    return "success";
  }
  if (s === "RUNNING" || s === "ASSIGNED" || s === "PLANNED" || s === "REVIEW" || s === "TESTING" || s === "IN_PROGRESS") {
    return "violet";
  }
  if (s === "WAITING_FOR_APPROVAL" || s === "APPROVAL_REQUIRED" || s === "RECONNECTING" || s === "UNCONFIGURED" || s === "DEGRADED") {
    return "warning";
  }
  if (s === "FAILED" || s === "ERROR" || s === "DENIED" || s === "TIMEOUT" || s === "UNREACHABLE" || s === "BLOCKED") {
    return "danger";
  }
  return "neutral";
}
