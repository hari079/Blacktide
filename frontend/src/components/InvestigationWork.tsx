import clsx from "clsx";
import { ArrowRight, BrainCircuit, ChevronDown, CircleCheck, CircleSlash, GitBranch, ListChecks, RotateCcw, ShieldAlert, Wrench } from "lucide-react";
import type { ReactNode } from "react";
import { fmt } from "../api";

/* Shapes of the report fields written by investigation/agents.py (plan_view, agent_runs, repairs). */
export interface PlanTask {
  id: string; agent: string; vessel?: string | null; vessel_mmsi?: number | null; vessel_name?: string | null;
  question?: string | null; depends_on: string[]; purpose?: string | null; status: "done" | "failed";
}
export interface PlanView {
  source: string; notes: string[]; attempts: { error?: string; raw?: unknown }[]; unsupported: string[];
  errors: Record<string, string>; tasks: PlanTask[]; waves: string[][];
}
export interface Step {
  n: number; by: string; thought?: string | null; action: string; args?: Record<string, unknown> | null;
  observation?: Record<string, unknown> | null; rejected?: string | null; evidence?: number; ms?: number;
}
export interface AgentRun {
  task: string; agent: string; vessel?: number | null; vessel_name?: string | null; question?: string | null;
  reasoner?: string | null; reasoner_note?: string | null; stop_reason?: string | null; steps?: Step[] | null;
  tool_calls?: number | null; ms?: number | null; evidence: number; rejected: { metric_name?: string | null; reason: string }[];
}
export interface Decision {
  claim: string; status: string; essential: boolean; agent?: string | null; tool?: string | null; action: "requery" | "drop" | "keep";
  why: string; metric_name?: string | null; sql_query_id?: string | null; requery_error?: string;
  discrepancy: { check?: string | null; expected?: unknown; found?: unknown; reason?: string | null };
}
export interface Repair { round: number; decisions: Decision[]; changed: string[]; unresolved: string[]; after: Record<string, string> }
export interface TriggerInfo { id: number; sender: string; sender_name: string; anomaly_id: number; anomaly_type: string; severity: string; summary?: string | null }

const AGENT_LABEL: Record<string, string> = {
  data_quality: "Data quality", analytics: "Analytics", route_intelligence: "Route intelligence", fleet: "Fleet",
};
export const agentLabel = (a?: string | null) => (a ? AGENT_LABEL[a] ?? fmt.label(a) : "unknown");

const SOURCE_LABEL: Record<string, string> = {
  llm: "written by the local model, checked against the schema", rules: "rule-based plan",
  "trigger policy": "fixed plan for automatic briefs",
};

function short(v: unknown): string {
  if (v == null) return "—";
  if (typeof v === "number") return fmt.num(v, 3);
  if (typeof v === "string") return v.length > 60 ? `${v.slice(0, 57)}…` : v;
  if (Array.isArray(v)) return v.length > 4 ? `${v.length} items` : v.map(short).join(", ");
  const s = JSON.stringify(v);
  return s.length > 60 ? `${s.slice(0, 57)}…` : s;
}

function Fold({ icon, title, meta, children, open }: { icon: ReactNode; title: string; meta?: ReactNode; children: ReactNode; open?: boolean }) {
  return (
    <details className="group mt-4 border border-line bg-panel" open={open}>
      <summary className="flex cursor-pointer list-none flex-wrap items-center gap-2 px-4 py-3">
        <ChevronDown size={14} className="text-ink-3 transition group-open:rotate-180" />
        <span className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-ink">{icon}{title}</span>
        {meta && <span className="text-[11.5px] text-ink-3">{meta}</span>}
      </summary>
      <div className="border-t border-line px-4 py-3">{children}</div>
    </details>
  );
}

function taskTarget(t: { vessel_name?: string | null; vessel_mmsi?: number | null; vessel?: number | string | null; question?: string | null }) {
  if (t.question) return `“${t.question}”`;
  const mmsi = t.vessel_mmsi ?? (typeof t.vessel === "number" ? t.vessel : null);
  return t.vessel_name ? `${t.vessel_name}${mmsi ? ` · ${mmsi}` : ""}` : mmsi ? `MMSI ${mmsi}` : "";
}

/** The task DAG: which specialist checks what, in which wave, and why the plan looks the way it does. */
export function PlanPanel({ plan }: { plan: PlanView }) {
  const byId = Object.fromEntries(plan.tasks.map((t) => [t.id, t]));
  return (
    <Fold icon={<GitBranch size={13} />} title="Plan" meta={<>{plan.tasks.length} tasks in {plan.waves.length} wave{plan.waves.length === 1 ? "" : "s"} · {SOURCE_LABEL[plan.source] ?? plan.source}</>}>
      <div className="flex flex-wrap items-stretch gap-2">
        {plan.waves.map((w, i) => (
          <div key={i} className="flex items-stretch gap-2">
            {i > 0 && <ArrowRight size={14} className="self-center text-ink-3" />}
            <div className="min-w-44 border border-line-2 bg-panel-2 p-2">
              <div className="label mb-1.5">Wave {i + 1}{w.length > 1 ? " · parallel" : ""}</div>
              <div className="space-y-1.5">
                {w.map((id) => {
                  const t = byId[id];
                  if (!t) return null;
                  return (
                    <div key={id} className={clsx("border-l-2 bg-panel px-2 py-1.5", t.status === "failed" ? "border-critical" : "border-brand-500")}>
                      <div className="flex items-center gap-1.5 text-[12.5px] font-medium text-ink">
                        <span className="font-mono text-[10.5px] text-ink-3">{t.id}</span>{agentLabel(t.agent)}
                        {t.status === "failed" && <CircleSlash size={12} className="text-critical" />}
                      </div>
                      <div className="truncate text-[11.5px] text-ink-2" title={taskTarget(t)}>{taskTarget(t)}</div>
                      {t.depends_on.length > 0 && <div className="text-[10.5px] text-ink-3">after {t.depends_on.join(", ")}</div>}
                      {t.purpose && <div className="mt-0.5 text-[11px] text-ink-3">{t.purpose}</div>}
                    </div>
                  );
                })}
              </div>
            </div>
          </div>
        ))}
      </div>
      {(plan.notes.length > 0 || plan.unsupported.length > 0 || plan.attempts.length > 0 || Object.keys(plan.errors).length > 0) && (
        <ul className="mt-3 space-y-1 text-[12.5px] leading-relaxed text-ink-2">
          {plan.attempts.filter((a) => a.error).map((a, i) => (
            <li key={`a${i}`} className="flex gap-2"><RotateCcw size={13} className="mt-0.5 shrink-0 text-warning" />Planner attempt {i + 1} was rejected by the schema: {a.error}</li>
          ))}
          {plan.notes.map((n, i) => <li key={`n${i}`} className="flex gap-2"><ShieldAlert size={13} className="mt-0.5 shrink-0 text-brand-500" />{n}</li>)}
          {plan.unsupported.map((u) => <li key={u} className="flex gap-2"><CircleSlash size={13} className="mt-0.5 shrink-0 text-warning" />Not checkable with this data: {u}</li>)}
          {Object.entries(plan.errors).map(([k, v]) => <li key={k} className="flex gap-2 text-critical"><CircleSlash size={13} className="mt-0.5 shrink-0" />{k} failed: {v}</li>)}
        </ul>
      )}
    </Fold>
  );
}

const BY_STYLE = (by: string) =>
  by === "llm" ? "bg-brand-100 text-brand-700" : by === "guardrail" ? "bg-warning/15 text-warning" : "bg-ink/5 text-ink-2";

function Observation({ o }: { o?: Record<string, unknown> | null }) {
  const entries = Object.entries(o ?? {}).slice(0, 6);
  if (!entries.length) return null;
  return (
    <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 font-mono text-[10.5px] text-ink-3">
      {entries.map(([k, v]) => <span key={k}>{k}={short(v)}</span>)}
    </div>
  );
}

/** Each specialist's tool loop: thought → action(args) → observation, and who decided each step. */
export function AgentRuns({ runs }: { runs: AgentRun[] }) {
  const calls = runs.reduce((s, r) => s + (r.tool_calls ?? 0), 0);
  return (
    <Fold icon={<Wrench size={13} />} title="Evidence gathering" meta={<>{runs.length} specialist runs · {calls} tool calls</>}>
      <div className="space-y-3">
        {runs.map((r) => (
          <div key={r.task} className="border border-line-2 bg-panel-2 p-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-[13px] font-medium text-ink">
                <span className="mr-1.5 font-mono text-[10.5px] text-ink-3">{r.task}</span>{agentLabel(r.agent)}
                <span className="ml-1.5 text-[12px] font-normal text-ink-3">{taskTarget(r)}</span>
              </div>
              <div className="flex items-center gap-2 text-[11px] text-ink-3">
                <span className="inline-flex items-center gap-1"><BrainCircuit size={12} />{r.reasoner === "llm" ? "model-led" : "rule-led"}</span>
                <span>{r.tool_calls ?? 0} calls · {r.evidence} evidence{r.ms != null ? ` · ${(r.ms / 1000).toFixed(1)} s` : ""}</span>
              </div>
            </div>
            <ol className="mt-2 space-y-1.5">
              {(r.steps ?? []).map((s) => (
                <li key={s.n} className={clsx("border-l-2 pl-2.5", s.rejected ? "border-critical/60" : s.action === "finish" ? "border-good/60" : "border-line-2")}>
                  <div className="flex flex-wrap items-center gap-1.5 text-[12px]">
                    <span className={clsx("rounded px-1.5 py-0.5 text-[10px] font-semibold", BY_STYLE(s.by))}>{s.by}</span>
                    <code className="font-mono text-[11.5px] text-ink">{s.action}({Object.entries(s.args ?? {}).map(([k, v]) => `${k}=${short(v)}`).join(", ")})</code>
                    {s.evidence ? <span className="text-[10.5px] text-good">+{s.evidence} evidence</span> : null}
                    {s.ms ? <span className="text-[10.5px] text-ink-3">{s.ms} ms</span> : null}
                  </div>
                  {s.thought && <div className="mt-0.5 text-[12px] italic text-ink-2">{s.thought}</div>}
                  {s.rejected && <div className="mt-0.5 text-[11.5px] text-critical">Not run: {s.rejected}</div>}
                  <Observation o={s.observation} />
                </li>
              ))}
            </ol>
            <div className="mt-2 text-[11.5px] text-ink-3">
              Stopped: {r.stop_reason ?? "finished"}{r.reasoner_note ? ` · ${r.reasoner_note}` : ""}
            </div>
            {r.rejected.length > 0 && (
              <div className="mt-1.5 text-[11.5px] text-warning">
                {r.rejected.length} evidence item{r.rejected.length === 1 ? "" : "s"} refused by the schema: {r.rejected.map((x) => x.metric_name ?? "item").join(", ")}
              </div>
            )}
          </div>
        ))}
      </div>
    </Fold>
  );
}

const ACTION_STYLE = { requery: "text-brand-600", drop: "text-ink-3", keep: "text-warning" } as const;

/** Validator → Investigation feedback: what failed, the exact discrepancy, and what was done about it. */
export function Repairs({ repairs, rejected }: { repairs: Repair[]; rejected: { metric_name?: string | null; agent?: string | null; reason: string }[] }) {
  if (!repairs.length && !rejected.length) {
    return (
      <div className="mt-4 flex items-center gap-2 border border-line bg-panel px-4 py-3 text-[12.5px] text-ink-2">
        <CircleCheck size={14} className="text-good" />Every claim matched the database on the first check; no correction round was needed.
      </div>
    );
  }
  return (
    <Fold icon={<ListChecks size={13} />} title="Self-correction" open
      meta={<>{repairs.length} round{repairs.length === 1 ? "" : "s"} of at most 2{rejected.length ? ` · ${rejected.length} evidence refused` : ""}</>}>
      <div className="space-y-3">
        {repairs.map((rp) => (
          <div key={rp.round}>
            <div className="label mb-1.5">Round {rp.round}</div>
            <div className="space-y-1.5">
              {rp.decisions.map((d) => {
                const after = rp.after[d.claim];
                return (
                  <div key={d.claim} className="grid gap-1 border border-line-2 bg-panel-2 px-3 py-2 text-[12.5px] sm:grid-cols-[auto_1fr_auto]">
                    <span className="font-mono text-[11px] text-ink-3">{d.claim}</span>
                    <div className="min-w-0">
                      <div className="text-ink">
                        {d.metric_name ?? "claim"} was <b className="text-critical">{d.status}</b>
                        {d.discrepancy.check ? <> on <code className="font-mono text-[11px]">{d.discrepancy.check}</code></> : null}
                        {(d.discrepancy.expected !== undefined || d.discrepancy.found !== undefined) &&
                          <span className="text-ink-2">: claimed {short(d.discrepancy.expected)}, database has {short(d.discrepancy.found)}</span>}
                      </div>
                      {d.discrepancy.reason && <div className="text-[11.5px] text-ink-3">{d.discrepancy.reason}</div>}
                      <div className="text-[11.5px] text-ink-2">
                        <b className={clsx("uppercase", ACTION_STYLE[d.action])}>{d.action}</b>
                        {d.action === "requery" && d.tool ? <> · {agentLabel(d.agent)} re-ran <code className="font-mono">{d.tool}</code></> : null} · {d.why}
                        {d.requery_error && <span className="text-critical"> · re-query failed: {d.requery_error}</span>}
                      </div>
                    </div>
                    <span className={clsx("self-start text-[11px] font-semibold", after === "verified" ? "text-good" : d.action === "drop" ? "text-ink-3" : "text-critical")}>
                      {after ? `now ${after}` : d.action === "drop" ? "removed" : rp.unresolved.includes(d.claim) ? "unresolved" : ""}
                    </span>
                  </div>
                );
              })}
            </div>
          </div>
        ))}
        {rejected.length > 0 && (
          <div>
            <div className="label mb-1.5">Evidence refused before drafting</div>
            <ul className="space-y-1 text-[12px] text-ink-2">
              {rejected.map((x, i) => <li key={i}><b>{x.metric_name ?? "item"}</b>{x.agent ? ` (${agentLabel(x.agent)})` : ""}: {x.reason}</li>)}
            </ul>
          </div>
        )}
      </div>
    </Fold>
  );
}
