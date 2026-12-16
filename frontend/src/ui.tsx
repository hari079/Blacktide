import clsx from "clsx";
import { AlertTriangle, CheckCircle2, ChevronRight, CircleAlert, Info, Loader2, OctagonAlert } from "lucide-react";
import { useEffect, useState, type CSSProperties, type ReactNode } from "react";
import { Link } from "react-router-dom";

/** Blacktide mark: a hull-shaped shield with a swell line. */
export function Logo({ size = 22, className }: { size?: number; className?: string }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" fill="none" className={className} aria-hidden>
      <path d="M5 6h22v11l-11 9L5 17z" stroke="currentColor" strokeWidth="2.2" strokeLinejoin="miter" />
      <path d="M9.5 16.5c2.2-1.6 4.4-1.6 6.5 0s4.3 1.6 6.5 0" stroke="currentColor" strokeWidth="1.8" />
      <path d="M12 10.5h8" stroke="currentColor" strokeWidth="1.8" />
    </svg>
  );
}

export function Card({ className, children, style }: { className?: string; children: ReactNode; style?: CSSProperties }) {
  return <section style={style} className={clsx("glass frame p-5", className)}>{children}</section>;
}

/** Panel header: mono label with optional icon, plus a right-hand slot (status pill, actions). */
export function CardHeader({ title, sub, right, icon }: { title: string; sub?: string; right?: ReactNode; icon?: ReactNode }) {
  return (
    <div className="mb-5 flex items-start justify-between gap-3">
      <div className="min-w-0">
        <h2 className="label flex items-center gap-2 text-ink-2">{icon}{title}</h2>
        {sub && <p className="card-sub mt-1.5">{sub}</p>}
      </div>
      {right}
    </div>
  );
}

/** One-line insight footer with an optional action. */
export function Insight({ children, action, to, tone = "brand" }: {
  children: ReactNode; action?: string; to?: string; tone?: "brand" | "critical";
}) {
  return (
    <div className="insight mt-5 justify-between">
      <span className="flex items-center gap-2">
        {tone === "critical" ? <CircleAlert size={14} className="shrink-0 text-critical" /> : <span className="h-1 w-1 shrink-0 bg-ink-2" />}
        <span>{children}</span>
      </span>
      {action && to && <Link to={to} className="link-btn shrink-0">{action}<ChevronRight size={12} /></Link>}
    </div>
  );
}

/** Status pill, e.g. "● ONLINE". Colour is always paired with a label. */
export function StatusPill({ tone = "good", children, pulse }: { tone?: "good" | "warning" | "critical" | "muted"; children: ReactNode; pulse?: boolean }) {
  const cls = {
    good: "border-good/30 bg-good/10 text-good", warning: "border-warning/30 bg-warning/10 text-warning",
    critical: "border-critical/30 bg-critical/10 text-critical", muted: "border-line bg-panel-2 text-ink-3",
  }[tone];
  const dot = { good: "bg-good", warning: "bg-warning", critical: "bg-critical", muted: "bg-ink-3" }[tone];
  return (
    <span className={clsx("status-pill", cls)}>
      <span className={clsx("h-1.5 w-1.5 rounded-full", dot, pulse && "animate-blink")} />{children}
    </span>
  );
}

export type Level = "NOMINAL" | "WARNING" | "CRITICAL";
const LEVEL: Record<string, { tone: "good" | "warning" | "critical"; icon: ReactNode; label: string }> = {
  NOMINAL: { tone: "good", icon: <CheckCircle2 size={12} />, label: "Nominal" },
  WARNING: { tone: "warning", icon: <AlertTriangle size={12} />, label: "Warning" },
  CRITICAL: { tone: "critical", icon: <OctagonAlert size={12} />, label: "Critical" },
};
const TONE_CLS = {
  good: "border-good/30 bg-good/10 text-good", warning: "border-warning/30 bg-warning/10 text-warning",
  critical: "border-critical/30 bg-critical/10 text-critical", muted: "border-line bg-panel-2 text-ink-3",
};
/** Status always ships with icon + label, never colour alone. */
export function LevelBadge({ level }: { level?: string | null }) {
  const l = LEVEL[level ?? ""];
  return (
    <span className={clsx("status-pill", l ? TONE_CLS[l.tone] : TONE_CLS.muted)}>
      {l ? l.icon : <Info size={12} />}{l ? l.label : "Not scored"}
    </span>
  );
}

const SEV: Record<string, string> = {
  critical: TONE_CLS.critical, high: TONE_CLS.critical,
  medium: "border-serious/30 bg-serious/10 text-serious", low: TONE_CLS.warning, info: TONE_CLS.muted,
};
export function SeverityBadge({ severity }: { severity: string }) {
  const icon = severity === "high" || severity === "critical" ? <OctagonAlert size={11} /> :
    severity === "medium" ? <AlertTriangle size={11} /> : <Info size={11} />;
  return <span className={clsx("status-pill", SEV[severity] ?? SEV.info)}>{icon}{severity}</span>;
}

// Map / chart class encoding: three named classes + Other.
export const CLASS_COLOR: Record<string, string> = { cargo: "#3b8ff0", tanker: "#f07a45", passenger: "#22c48a" };
export const OTHER_COLOR = "#6b6b76";
export const classColor = (c?: string | null) => CLASS_COLOR[c ?? ""] ?? OTHER_COLOR;
export const classGroup = (c?: string | null) => (c && c in CLASS_COLOR ? c : "other");

export function ClassDot({ cls }: { cls?: string | null }) {
  return <span className="inline-block h-2 w-2 rounded-full" style={{ background: classColor(cls) }} />;
}

export function Spinner({ label }: { label?: string }) {
  return <div className="flex items-center gap-2 font-mono text-[11px] uppercase tracking-wider text-ink-3"><Loader2 size={14} className="animate-spin" />{label ?? "Loading"}</div>;
}

export function ErrorBox({ error }: { error: unknown }) {
  const msg = error instanceof Error ? error.message : String(error);
  return <div className="border border-critical/30 bg-critical/5 px-4 py-3 text-sm text-critical">{msg}</div>;
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="border border-dashed border-line px-4 py-8 text-center text-sm text-ink-3">{children}</div>;
}

export function Stat({ label, value, sub }: { label: string; value: ReactNode; sub?: ReactNode }) {
  return (
    <div>
      <div className="num text-[22px] text-ink">{value}</div>
      <div className="label mt-1">{label}</div>
      {sub && <div className="mt-0.5 text-xs text-ink-3">{sub}</div>}
    </div>
  );
}

export function Segmented<T extends string>({ value, options, onChange }: {
  value: T; options: { value: T; label: string }[]; onChange: (v: T) => void;
}) {
  return (
    <div className="flex flex-wrap gap-1">
      {options.map((o) => (
        <button key={o.value} type="button" onClick={() => onChange(o.value)} className={clsx("chip", value === o.value && "chip-active")}>{o.label}</button>
      ))}
    </div>
  );
}

/** Animates from the previous value to the new one (respects reduced motion). */
/** One digit as a vertical 0-9 strip that slides to its value. The hidden digit in normal flow keeps the
 *  width and the text baseline, so the number lines up with units written next to it. */
function DigitColumn({ d, ready }: { d: number; ready: boolean }) {
  return (
    <span className="relative inline-block" style={{ clipPath: "inset(0 -0.15em)" }} aria-hidden>
      <span className="invisible">0</span>
      <span className="absolute left-0 top-0 flex flex-col motion-safe:transition-transform motion-safe:duration-[1800ms]"
        style={{ transform: `translateY(-${(ready ? d : 0) * 10}%)`, transitionTimingFunction: "cubic-bezier(.22,1,.36,1)" }}>
        {Array.from({ length: 10 }, (_, i) => <span key={i}>{i}</span>)}
      </span>
    </span>
  );
}

/** A number whose digits slide to each new value (odometer style); on first show they roll up from 0. */
export function CountUp({ value, decimals = 0, className }: { value: number | null | undefined; decimals?: number; duration?: number; className?: string }) {
  const [ready, setReady] = useState(false);
  useEffect(() => { const t = window.setTimeout(() => setReady(true), 40); return () => window.clearTimeout(t); }, []);
  if (value == null) return <span className={className}>—</span>;
  const text = value.toLocaleString("en-GB", { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
  const chars = [...text];
  return (
    <span className={clsx(className, "inline-flex whitespace-nowrap tabular-nums")} aria-label={text} role="text">
      {chars.map((c, i) => {
        const key = chars.length - i;  // keyed from the right, so units stay units when the number gains a digit
        return /\d/.test(c) ? <DigitColumn key={key} d={Number(c)} ready={ready} /> : <span key={key} aria-hidden>{c}</span>;
      })}
    </span>
  );
}

/** "updated 4 s ago" for a query's last successful fetch; ticks every second. */
export function Freshness({ at, className }: { at: number | undefined; className?: string }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { const t = window.setInterval(() => setNow(Date.now()), 1000); return () => window.clearInterval(t); }, []);
  if (!at) return null;
  const s = Math.max(0, Math.round((now - at) / 1000));
  return (
    <span className={clsx("inline-flex items-center gap-1.5 font-mono text-[10.5px] text-ink-3", className)}>
      <span className="live-dot" />live · updated {s < 2 ? "just now" : `${s} s ago`}
    </span>
  );
}

/** Thin horizontal meter with a label and value, as used for coverage breakdowns. */
export function Meter({ label, value, max, right, delay = 0 }: { label: ReactNode; value: number; max: number; right?: ReactNode; delay?: number }) {
  return (
    <div>
      <div className="flex items-baseline justify-between gap-3 text-[12px]">
        <span className="truncate text-ink-2">{label}</span>
        <span className="num text-ink">{right ?? value.toLocaleString("en-GB")}</span>
      </div>
      <div className="mt-1.5 h-[5px] bg-[repeating-linear-gradient(90deg,rgb(var(--line-2))_0_2px,transparent_2px_4px)]">
        <div className="h-full origin-left animate-growx bg-[repeating-linear-gradient(90deg,rgb(var(--ink))_0_2px,transparent_2px_4px)] transition-[width] duration-700 ease-out"
          style={{ width: `${Math.max(1, (value / Math.max(1, max)) * 100)}%`, animationDelay: `${delay}ms` }} />
      </div>
    </div>
  );
}

/** Mini bar spark: the last bar is highlighted. */
export function BarSpark({ values, className }: { values: number[]; className?: string }) {
  const max = Math.max(1, ...values);
  return (
    <div className={clsx("flex h-12 items-end gap-[3px]", className)} aria-hidden>
      {values.map((v, i) => (
        <div key={i} className={clsx("w-3 origin-bottom animate-grow", i === values.length - 1 ? "bg-ink" : "bg-line-2")}
          style={{ height: `${Math.max(6, (v / max) * 100)}%`, animationDelay: `${i * 60}ms` }} />
      ))}
    </div>
  );
}

/** Decorative radar: concentric rings, a rotating sweep and blips. */
export function Radar({ size = 120, blips = [], className }: { size?: number; blips?: { x: number; y: number }[]; className?: string }) {
  return (
    <div className={clsx("relative", className)} style={{ width: size, height: size }} aria-hidden>
      <svg viewBox="0 0 100 100" className="absolute inset-0 h-full w-full">
        {[48, 34, 20].map((r) => <circle key={r} cx="50" cy="50" r={r} fill="none" stroke="rgb(var(--line-2))" strokeWidth="0.6" />)}
        <path d="M50 2v96M2 50h96" stroke="rgb(var(--line))" strokeWidth="0.5" />
      </svg>
      <div className="absolute inset-0 animate-sweep rounded-full"
        style={{ background: "conic-gradient(from 0deg, rgb(var(--ink) / .22), rgb(var(--ink) / 0) 70deg, transparent 360deg)" }} />
      {blips.map((b, i) => (
        <span key={i} className="absolute h-1.5 w-1.5 -translate-x-1/2 -translate-y-1/2 rounded-full bg-ink"
          style={{ left: `${b.x}%`, top: `${b.y}%` }}>
          <span className="absolute inset-0 animate-ping2 rounded-full bg-ink" style={{ animationDelay: `${i * 400}ms` }} />
        </span>
      ))}
    </div>
  );
}
