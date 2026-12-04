import clsx from "clsx";
import { BrainCircuit, CircleCheck, CircleSlash, Loader2, Zap } from "lucide-react";
import { fmt, type S } from "../api";

type RunT = S["AgentRun"];
type Task = S["ProgressTask"];

const AGENT: Record<string, string> = {
  data_quality: "Data quality", analytics: "Analytics", route_intelligence: "Route intelligence", fleet: "Fleet",
};
// Order of the orchestrator's stages; a fixed node is "done" once the run is past its stage.
const STAGES = ["planning", "gathering", "drafting", "explaining", "validating", "correcting", "reporting", "done"];
const FIXED = [
  { id: "investigation", name: "Investigation", sub: "typed evidence → claims", at: ["drafting", "correcting"] },
  { id: "explainability", name: "Explainability", sub: "why each warning", at: ["explaining"] },
  { id: "validator", name: "Validator", sub: "re-runs every query", at: ["validating", "correcting"] },
  { id: "reporting", name: "Reporting", sub: "plain-language report", at: ["reporting"] },
];
const NW = 150, NH = 62, COL = 182, TOP = 34;

type State = "pending" | "running" | "done" | "failed";

function fixedState(at: string[], stage: string, status: string): State {
  if (status === "failed" || status === "blocked") return at.includes("validating") && status === "blocked" ? "failed" : "done";
  const i = STAGES.indexOf(stage);
  if (at.includes(stage)) return "running";
  if (stage === "done" || stage === "declined") return "done";
  return i > Math.max(...at.map((s) => STAGES.indexOf(s))) ? "done" : "pending";
}

function short(v: unknown) {
  const s = typeof v === "number" ? fmt.num(v, 2) : String(v);
  return s.length > 10 ? s.slice(0, 9) + "…" : s;
}

function Node({ x, y, title, sub, foot, state, icon }: {
  x: number; y: number; title: string; sub?: string; foot?: string; state: State; icon?: "llm" | "trigger";
}) {
  const stroke = state === "running" ? "rgb(var(--good))" : state === "failed" ? "rgb(var(--critical))" :
    state === "done" ? "rgb(var(--ink-2))" : "rgb(var(--line-2))";
  return (
    <g transform={`translate(${x} ${y})`} opacity={state === "pending" ? 0.55 : 1}>
      {state === "running" && (
        <rect x={-5} y={-5} width={NW + 10} height={NH + 10} fill="none" stroke="rgb(var(--good))" strokeOpacity={0.45}>
          <animate attributeName="stroke-opacity" values="0.6;0.1;0.6" dur="1.4s" repeatCount="indefinite" />
        </rect>
      )}
      <rect width={NW} height={NH} fill={state === "running" ? "rgb(var(--panel-3))" : "rgb(var(--panel))"} stroke={stroke}
        strokeWidth={state === "pending" ? 1 : 1.5} strokeDasharray={state === "pending" ? "4 3" : undefined} />
      <circle cx={12} cy={15} r={4} fill={state === "running" ? "rgb(var(--good))" : state === "done" ? "rgb(var(--ink-2))" :
        state === "failed" ? "rgb(var(--critical))" : "rgb(var(--line-3))"}>
        {state === "running" && <animate attributeName="opacity" values="1;0.25;1" dur="0.9s" repeatCount="indefinite" />}
      </circle>
      <text x={23} y={19} className="fill-ink text-[12.5px] font-medium">{title}</text>
      {icon === "llm" && <text x={NW - 10} y={19} textAnchor="end" className="fill-ink-3 font-mono text-[9px]">LLM</text>}
      {sub && <text x={12} y={36} className="fill-ink-2 text-[11px]">{sub.length > 22 ? sub.slice(0, 21) + "…" : sub}</text>}
      {foot && <text x={12} y={53} className={clsx("font-mono text-[9.5px]", state === "running" ? "fill-good" : "fill-ink-3")}>
        {foot.length > 26 ? foot.slice(0, 25) + "…" : foot}</text>}
    </g>
  );
}

function Edge({ d, hot, id }: { d: string; hot: boolean; id: string }) {
  return (
    <g>
      <path id={id} d={d} fill="none" stroke={hot ? "rgb(var(--good))" : "rgb(var(--line-3))"} strokeWidth={hot ? 1.6 : 1}
        markerEnd={`url(#${hot ? "dag-hot" : "dag-arr"})`} className={hot ? "flow-line" : undefined} />
      {hot && (
        <circle r={3.2} fill="rgb(var(--good))">
          <animateMotion dur="1.3s" repeatCount="indefinite"><mpath href={`#${id}`} /></animateMotion>
        </circle>
      )}
    </g>
  );
}

const curve = (x1: number, y1: number, x2: number, y2: number) => `M${x1} ${y1} C ${(x1 + x2) / 2} ${y1}, ${(x1 + x2) / 2} ${y2}, ${x2 - 6} ${y2}`;

function taskFoot(t: Task): string {
  if (t.status === "running") {
    const s = t.step;
    if (!s) return "starting…";
    const args = Object.entries(s.args ?? {}).slice(0, 2).map(([k, v]) => `${k}=${short(v)}`).join(",");
    return `▸ ${s.action}(${args})`;
  }
  if (t.status === "done") return `✓ ${t.tool_calls ?? t.steps} calls · ${t.evidence ?? 0} evidence`;
  if (t.status === "failed") return "✗ failed";
  return "waiting";
}

/** The run's task DAG as the orchestrator executes it: planner → specialist waves → shared checks. */
export function LiveDag({ run }: { run: RunT }) {
  const p = run.progress;
  if (!p) return <div className="grid h-48 place-items-center text-[13px] text-ink-3">This run has no plan to show.</div>;
  const stage = p.stage;
  const tasks = Object.fromEntries(p.tasks.map((t) => [t.id, t]));
  const waves = p.waves.length ? p.waves : p.tasks.length ? [p.tasks.map((t) => t.id)] : [];
  const tallest = Math.max(1, ...waves.map((w) => w.length));
  const H = TOP + tallest * (NH + 22) + 40;
  const midY = TOP + (tallest * (NH + 22) - 22) / 2 - NH / 2;
  const cols = 2 + Math.max(1, waves.length) + FIXED.length;
  const W = cols * COL + 10;
  const pos: Record<string, [number, number]> = {};
  pos.question = [10, midY];
  pos.planner = [10 + COL, midY];
  waves.forEach((w, wi) => {
    const x = 10 + COL * (2 + wi);
    const block = w.length * (NH + 22) - 22;
    const y0 = TOP + (tallest * (NH + 22) - 22 - block) / 2;
    w.forEach((id, k) => { pos[id] = [x, y0 + k * (NH + 22)]; });
  });
  FIXED.forEach((f, i) => { pos[f.id] = [10 + COL * (2 + Math.max(1, waves.length) + i), midY]; });

  const plannerState: State = stage === "planning" ? "running" : "done";
  const stateOf = (id: string): State => {
    if (id === "question") return "done";
    if (id === "planner") return plannerState;
    const f = FIXED.find((x) => x.id === id);
    if (f) return fixedState(f.at, stage, run.status);
    return (tasks[id]?.status as State) ?? "pending";
  };
  const ends = p.tasks.filter((t) => !p.tasks.some((o) => o.depends_on.includes(t.id)));
  const edges: [string, string][] = [["question", "planner"],
    ...p.tasks.filter((t) => !t.depends_on.length).map((t) => ["planner", t.id] as [string, string]),
    ...p.tasks.flatMap((t) => t.depends_on.map((d) => [d, t.id] as [string, string])),
    ...ends.map((t) => [t.id, "investigation"] as [string, string]),
    ["investigation", "explainability"], ["explainability", "validator"], ["validator", "reporting"]];
  const correcting = stage === "correcting";
  const [vx, vy] = pos.validator, [ix] = pos.investigation;

  return (
    <div className="overflow-x-auto">
      <svg viewBox={`0 0 ${W} ${H}`} className="h-auto min-w-[760px] w-full" role="img" aria-label="Live task graph of the selected investigation">
        <defs>
          <marker id="dag-arr" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L8 4L0 8z" fill="rgb(var(--line-3))" /></marker>
          <marker id="dag-hot" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto"><path d="M0 0L8 4L0 8z" fill="rgb(var(--good))" /></marker>
        </defs>
        {waves.map((w, wi) => (
          <text key={wi} x={10 + COL * (2 + wi) + NW / 2} y={16} textAnchor="middle" className="fill-ink-3 font-mono text-[10px] uppercase tracking-[0.14em]">
            Wave {wi + 1}{w.length > 1 ? " · parallel" : ""}
          </text>
        ))}
        <text x={pos.investigation[0]} y={16} className="fill-ink-3 font-mono text-[10px] uppercase tracking-[0.14em]">Verify and report</text>
        {edges.map(([a, b]) => {
          const [x1, y1] = pos[a], [x2, y2] = pos[b];
          if (!pos[a] || !pos[b]) return null;
          const hot = stateOf(b) === "running" && stateOf(a) !== "pending";
          return <Edge key={`${a}-${b}`} id={`e-${run.id.slice(0, 6)}-${a}-${b}`} hot={hot} d={curve(x1 + NW, y1 + NH / 2, x2, y2 + NH / 2)} />;
        })}
        {/* validator -> investigation correction loop */}
        <path d={`M${vx + NW / 2} ${vy} C ${vx + NW / 2} ${vy - 46}, ${ix + NW / 2} ${vy - 46}, ${ix + NW / 2} ${vy - 6}`} fill="none"
          stroke={correcting ? "rgb(var(--warning))" : "rgb(var(--line-3))"} strokeDasharray="4 4" strokeWidth={correcting ? 1.6 : 1}
          markerEnd="url(#dag-arr)" className={correcting ? "flow-line" : undefined} />
        <text x={(vx + ix + NW) / 2} y={vy - 40} textAnchor="middle" className={clsx("font-mono text-[9.5px] uppercase tracking-wider", correcting ? "fill-warning" : "fill-ink-3")}>
          {p.round ? `correction round ${p.round} of 2` : "mismatch → retry (≤ 2)"}
        </text>
        <Node x={pos.question[0]} y={pos.question[1]} state="done" title={run.origin === "trigger" ? "Trigger" : "Question"}
          sub={run.question ?? "Ship investigation"} foot={run.origin === "trigger" ? "signed by a data agent" : run.created_by} />
        <Node x={pos.planner[0]} y={pos.planner[1]} state={plannerState} title="Planner" icon={p.source === "llm" ? "llm" : undefined}
          sub={p.source ? `plan: ${p.source}` : "writing the plan…"} foot={p.tasks.length ? `${p.tasks.length} tasks · ${waves.length} wave${waves.length === 1 ? "" : "s"}` : "…"} />
        {p.tasks.map((t) => (
          <Node key={t.id} x={pos[t.id][0]} y={pos[t.id][1]} state={(t.status as State) ?? "pending"} title={`${t.id} ${AGENT[t.agent] ?? t.agent}`}
            sub={t.label} foot={taskFoot(t)} icon={t.reasoner === "llm" || t.step?.by === "llm" ? "llm" : undefined} />
        ))}
        {FIXED.map((f) => {
          const st = stateOf(f.id);
          const foot = f.id === "validator" && p.counts ? `${p.counts.verified ?? 0} verified${p.failed ? ` · ${p.failed} failed` : ""}`
            : f.id === "investigation" && p.claims ? `${p.claims} claims` : st === "running" ? "working…" : st === "done" ? "✓ done" : "waiting";
          return <Node key={f.id} x={pos[f.id][0]} y={pos[f.id][1]} state={st} title={f.name} sub={f.sub} foot={foot} />;
        })}
      </svg>
    </div>
  );
}

/** What each specialist is doing right now: its current tool call and the reasoning behind it. */
export function StepFeed({ run }: { run: RunT }) {
  const tasks = run.progress?.tasks ?? [];
  if (!tasks.length) return null;
  return (
    <div className="mt-3 grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
      {tasks.map((t) => {
        const s = t.step;
        const Icon = t.status === "running" ? Loader2 : t.status === "done" ? CircleCheck : t.status === "failed" ? CircleSlash : Zap;
        return (
          <div key={t.id} className={clsx("border bg-panel-2 p-2.5 transition-colors", t.status === "running" ? "border-good/50" : "border-line")}>
            <div className="flex items-center gap-1.5 text-[12px] font-medium text-ink">
              <Icon size={13} className={clsx(t.status === "running" && "animate-spin text-good", t.status === "done" && "text-ink-2", t.status === "failed" && "text-critical", t.status === "pending" && "text-ink-3")} />
              <span className="font-mono text-[10.5px] text-ink-3">{t.id}</span>{AGENT[t.agent] ?? t.agent}
              <span className="ml-auto truncate text-[11px] font-normal text-ink-3">{t.label}</span>
            </div>
            <div className="mt-1.5 flex gap-[3px]" aria-label={`${t.steps} steps`}>
              {Array.from({ length: Math.max(t.steps, 1) }, (_, i) => (
                <span key={i} className={clsx("h-1 flex-1", i < t.steps - 1 || t.status === "done" ? "bg-ink/60" : t.status === "running" ? "animate-pulse bg-good" : "bg-line")} />
              ))}
            </div>
            {s ? (
              <div className="mt-1.5 text-[11.5px] leading-snug">
                <span className={clsx("mr-1 rounded px-1 py-px font-mono text-[9.5px]", s.by === "llm" ? "bg-brand-100 text-brand-700" : "bg-ink/5 text-ink-2")}>
                  {s.by === "llm" ? <><BrainCircuit size={9} className="mr-0.5 inline" />llm</> : s.by}
                </span>
                <code className="font-mono text-[11px] text-ink">{s.action}</code>
                {s.thought && <div className="mt-0.5 line-clamp-2 italic text-ink-3">{s.thought}</div>}
              </div>
            ) : <div className="mt-1.5 text-[11.5px] text-ink-3">{t.status === "pending" ? "waiting for its wave" : "—"}</div>}
          </div>
        );
      })}
    </div>
  );
}
