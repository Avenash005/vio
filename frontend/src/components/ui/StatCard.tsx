import type { ReactNode } from "react";

interface StatCardProps {
  label: string;
  value: string | number;
  hint?: string;
  icon: ReactNode;
}

export function StatCard({ label, value, hint, icon }: StatCardProps) {
  return (
    <div className="rounded-xl border border-charcoal-700 bg-charcoal-900/90 p-4">
      <div className="flex items-center justify-between">
        <span className="text-xs font-medium uppercase tracking-wider text-slate-400">{label}</span>
        <span className="rounded-lg bg-violetstar-600/15 p-2 text-violetstar-400">{icon}</span>
      </div>
      <div className="mt-2.5 text-2xl font-semibold tracking-tight text-slate-100">{value}</div>
      {hint && <p className="mt-1 text-xs text-slate-400">{hint}</p>}
    </div>
  );
}
