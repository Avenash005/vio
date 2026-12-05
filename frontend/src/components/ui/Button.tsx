import type { ButtonHTMLAttributes, ReactNode } from "react";

type Variant = "primary" | "secondary" | "danger" | "ghost";
type Size = "sm" | "md";

const VARIANT_CLASSES: Record<Variant, string> = {
  primary:
    "bg-violetstar-600 hover:bg-violetstar-500 text-white border border-violetstar-500/40 disabled:opacity-50",
  secondary:
    "bg-charcoal-800 hover:bg-charcoal-700 text-slate-100 border border-charcoal-700 disabled:opacity-50",
  danger:
    "bg-rose-600/20 hover:bg-rose-600/30 text-rose-200 border border-rose-500/40 disabled:opacity-50",
  ghost:
    "bg-transparent hover:bg-charcoal-800 text-slate-300 border border-transparent disabled:opacity-50",
};

const SIZE_CLASSES: Record<Size, string> = {
  sm: "px-2.5 py-1.5 text-xs",
  md: "px-3.5 py-2 text-sm",
};

interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  size?: Size;
  children: ReactNode;
}

export function Button({
  variant = "secondary",
  size = "md",
  className = "",
  type = "button",
  children,
  ...rest
}: ButtonProps) {
  return (
    <button
      type={type}
      className={`inline-flex items-center justify-center gap-1.5 rounded-lg font-medium transition-colors focus:outline-none focus:ring-2 focus:ring-violetstar-500/50 ${VARIANT_CLASSES[variant]} ${SIZE_CLASSES[size]} ${className}`}
      {...rest}
    >
      {children}
    </button>
  );
}
