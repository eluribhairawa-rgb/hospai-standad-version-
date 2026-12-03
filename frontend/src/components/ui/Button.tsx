import type { ButtonHTMLAttributes, ReactNode } from "react";
import { cn } from "../../lib/cn";

type ButtonVariant = "default" | "primary" | "secondary" | "ghost" | "destructive";
type ButtonSize = "default" | "sm" | "lg";

type Props = ButtonHTMLAttributes<HTMLButtonElement> & {
  children: ReactNode;
  variant?: ButtonVariant;
  size?: ButtonSize;
};

const variantClassMap: Record<ButtonVariant, string> = {
  default: "secondary",
  primary: "primary",
  secondary: "secondary",
  ghost: "ghost",
  destructive: "destructive",
};

const sizeClassMap: Record<ButtonSize, string> = {
  default: "",
  sm: "ui-button-sm",
  lg: "ui-button-lg",
};

export default function Button({ children, variant, size = "default", className, style, ...props }: Props) {
  const hasPrimaryClass = typeof className === "string" && /\bprimary\b/.test(className);
  const bg = String(style?.background || style?.backgroundColor || "").trim().toLowerCase();
  const hasDarkBg = bg === "#1b3b5a" || bg === "#143554" || bg === "#0f1d2e" || bg === "#1e4e79";
  const resolvedVariant: ButtonVariant = variant ?? (hasPrimaryClass || (hasDarkBg && !style?.color) ? "primary" : "secondary");

  return (
    <button
      {...props}
      style={style}
      className={cn(
        "ui-button",
        variantClassMap[resolvedVariant],
        sizeClassMap[size],
        className,
      )}
    >
      {children}
    </button>
  );
}
