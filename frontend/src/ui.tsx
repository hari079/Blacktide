import clsx from "clsx";
import { AlertTriangle, CheckCircle2, ChevronRight, CircleAlert, Info, Loader2, MoreHorizontal, OctagonAlert, Sparkles } from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";

export function Card({ className, children }: { className?: string; children: ReactNode }) {
  return <section className={clsx("glass p-6", className)}>{children}</section>;
}

export function CardHeader({ title, sub, right }: { title: string; sub?: string; right?: ReactNode }) {
  return (
    <div className="mb-4 flex items-start justify-between gap-3">
      <div>
        <h2 className="card-title">{title}</h2>
        {sub && <p className="card-sub mt-0.5">{sub}</p>}
      </div>
      {right ?? <button className="icon-btn" aria-label="More"><MoreHorizontal size={16} /></button>}
    </div>
  );
}

/** The reference's signature footer: sparkle + one-line insight + a pill action. */
export function Insight({ children, action, to, tone = "brand" }: {
  children: ReactNode; action?: string; to?: string; tone?: "brand" | "critical";
}) {
  return (
    <div className={clsx("insight mt-4 justify-between", tone === "critical" && "border-critical/20 bg-critical/5")}>
      <span className="flex items-center gap-2">
        {tone === "critical" ? <CircleAlert size={15} className="text-critical" /> : <Sparkles size={15} className="text-brand-500" />}
        <span>{children}</span>
      </span>
      {action && to && <Link to={to} className="link-btn shrink-0">{action}<ChevronRight size={13} /></Link>}
    </div>
  );
}

export type Level = "NOMINAL" | "WARNING" | "CRITICAL";
const LEVEL: Record<string, { cls: string; icon: ReactNode; label: string }> = {
  NOMINAL: { cls: "bg-good/10 text-good", icon: <CheckCircle2 size={13} />, label: "Nominal" },
  WARNING: { cls: "bg-warning/15 text-[#9a6a00]", icon: <AlertTriangle size={13} />, label: "Warning" },
  CRITICAL: { cls: "bg-critical/10 text-critical", icon: <OctagonAlert size={13} />, label: "Critical" },
};
/** Status always ships with icon + label, never colour alone. */
export function LevelBadge({ level }: { level?: string | null }) {
  const l = LEVEL[level ?? ""] ?? { cls: "bg-ink/5 text-ink-3", icon: <Info size={13} />, label: "Not scored" };
  return <span className={clsx("inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-xs font-semibold", l.cls)}>{l.icon}{l.label}</span>;
}

const SEV: Record<string, string> = {
  critical: "bg-critical/10 text-critical", high: "bg-critical/10 text-critical",
  medium: "bg-serious/15 text-[#a4461c]", low: "bg-warning/15 text-[#8a6100]", info: "bg-ink/5 text-ink-2",
};
export function SeverityBadge({ severity }: { severity: string }) {
  const icon = severity === "high" || severity === "critical" ? <OctagonAlert size={12} /> :
    severity === "medium" ? <AlertTriangle size={12} /> : <Info size={12} />;
  return <span className={clsx("inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-semibold capitalize", SEV[severity] ?? SEV.info)}>{icon}{severity}</span>;
}

// Map / chart class encoding: three named classes + Other (all-pairs cap for spatial views).
export const CLASS_COLOR: Record<string, string> = { cargo: "#2a78d6", tanker: "#eb6834", passenger: "#1baf7a" };
export const OTHER_COLOR = "#9aa0b4";
export const classColor = (c?: string | null) => CLASS_COLOR[c ?? ""] ?? OTHER_COLOR;
export const classGroup = (c?: string | null) => (c && c in CLASS_COLOR ? c : "other");

export function ClassDot({ cls }: { cls?: string | null }) {
  return <span className="inline-block h-2.5 w-2.5 rounded-full" style={{ background: classColor(cls) }} />;
}

export function Spinner({ label }: { label?: string }) {
  return <div className="flex items-center gap-2 text-sm text-ink-3"><Loader2 size={16} className="animate-spin" />{label ?? "Loading"}</div>;
}

export function ErrorBox({ error }: { error: unknown }) {
  const msg = error instanceof Error ? error.message : String(error);
  return <div className="rounded-2xl border border-critical/20 bg-critical/5 px-4 py-3 text-sm text-critical">{msg}</div>;
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="rounded-2xl border border-dashed border-ink/10 px-4 py-6 text-center text-sm text-ink-3">{children}</div>;
}

export function Stat({ label, value, sub }: { label: string; value: ReactNode; sub?: ReactNode }) {
  return (
    <div>
      <div className="num text-[22px] text-ink">{value}</div>
      <div className="label mt-0.5">{label}</div>
      {sub && <div className="mt-0.5 text-xs text-ink-3">{sub}</div>}
    </div>
  );
}

export function Segmented<T extends string>({ value, options, onChange }: {
  value: T; options: { value: T; label: string }[]; onChange: (v: T) => void;
}) {
  return (
    <div className="flex flex-wrap gap-1.5">
      {options.map((o) => (
        <button key={o.value} onClick={() => onChange(o.value)} className={clsx("chip", value === o.value && "chip-active")}>{o.label}</button>
      ))}
    </div>
  );
}
