import { BookOpenCheck, Bot, BrainCircuit, Database, FileText, Lightbulb, MessageSquare, Network, PenLine, Search, ShieldCheck, Sparkles, Zap, type LucideIcon } from "lucide-react";
import type { S } from "../api";

/* The investigation system drawn as an agent workflow: a main agent (orchestrator) whose tools are the
   specialist sub-agents, each with its own model, memory and tools, and a RAG pipeline that retrieves
   evidence from the AIS database, verifies it and lets the local LLM write the answer. Live state comes
   from the selected run's progress: green = working now, solid = done, faded = not needed by this plan. */

type RunT = S["AgentRun"];
type AgentT = S["Agent"];
type Icon = LucideIcon;
type State = "idle" | "pending" | "running" | "done" | "failed" | "skipped";

const W = 1200, H = 990;
const GREEN = "rgb(var(--good))";
const STAGES = ["planning", "gathering", "drafting", "explaining", "validating", "correcting", "reporting", "done"];
const SPECIALISTS: { id: string; name: string; memory: [string, string] }[] = [
  { id: "fleet", name: "Fleet", memory: ["Memory", "region scope"] },
  { id: "data_quality", name: "Data quality", memory: ["Memory", "track cache"] },
  { id: "analytics", name: "Analytics", memory: ["Memory", "track cache"] },
  { id: "route_intelligence", name: "Route intelligence", memory: ["Memory", "track cache"] },
];

function stageState(run: RunT | undefined, at: string[]): State {
  if (!run?.progress) return "idle";
  const { stage } = run.progress;
  if (stage === "failed") return "failed";
  if (at.includes(stage)) return "running";
  if (stage === "done") return "done";
  if (stage === "declined" || stage === "blocked") return at.includes("validating") && stage === "blocked" ? "failed" : "skipped";
  return STAGES.indexOf(stage) > Math.max(...at.map((s) => STAGES.indexOf(s))) ? "done" : "pending";
}

const stroke = (s: State) => s === "running" ? GREEN : s === "failed" ? "rgb(var(--critical))" : s === "done" ? "rgb(var(--ink-2))" : "rgb(var(--line-3))";
const fade = (s: State) => (s === "skipped" ? 0.35 : s === "pending" ? 0.6 : 1);

function Glow({ x, y, w, h, r }: { x: number; y: number; w: number; h: number; r: number }) {
  return (
    <rect x={x - 5} y={y - 5} width={w + 10} height={h + 10} rx={r + 5} fill="none" stroke={GREEN} strokeWidth={2}>
      <animate attributeName="stroke-opacity" values="0.7;0.1;0.7" dur="1.3s" repeatCount="indefinite" />
    </rect>
  );
}

/** A connector; animated dots run along it while its target works. */
function Edge({ d, hot, dashed, label, lx, ly }: { d: string; hot?: boolean; dashed?: boolean; label?: string; lx?: number; ly?: number }) {
  return (
    <g>
      <path d={d} fill="none" stroke={hot ? GREEN : "rgb(var(--line-3))"} strokeWidth={hot ? 1.8 : 1.2}
        strokeDasharray={dashed ? "5 5" : undefined} className={hot ? "flow-line" : undefined} />
      {hot && <circle r={3.5} fill={GREEN}><animateMotion dur="1.4s" repeatCount="indefinite" path={d} /></circle>}
      {label && <text x={lx} y={ly} textAnchor="middle" className="fill-ink-3 font-mono text-[9.5px] uppercase tracking-wider">{label}</text>}
    </g>
  );
}

function Port({ x, y, label }: { x: number; y: number; label: string }) {
  return (
    <g>
      <rect x={x - 4.5} y={y - 4.5} width={9} height={9} transform={`rotate(45 ${x} ${y})`} fill="rgb(var(--brand-500))" opacity={0.85} />
      <text x={x} y={y + 17} textAnchor="middle" className="fill-ink-3 text-[9.5px]">{label}</text>
    </g>
  );
}

/** Round sub-node (model, memory, tool), labelled underneath. */
function Sub({ x, y, icon: I, l1, l2, state = "idle", r = 20 }: { x: number; y: number; icon: Icon; l1: string; l2?: string; state?: State; r?: number }) {
  return (
    <g opacity={fade(state)}>
      {state === "running" && (
        <circle cx={x} cy={y} r={r + 6} fill="none" stroke={GREEN} strokeWidth={2}>
          <animate attributeName="r" values={`${r + 3};${r + 9};${r + 3}`} dur="1.2s" repeatCount="indefinite" />
          <animate attributeName="stroke-opacity" values="0.8;0.1;0.8" dur="1.2s" repeatCount="indefinite" />
        </circle>
      )}
      <circle cx={x} cy={y} r={r} fill={state === "running" ? "rgb(var(--panel-3))" : "rgb(var(--panel))"} stroke={stroke(state)} strokeWidth={1.4} />
      <I size={r - 2} x={x - (r - 2) / 2} y={y - (r - 2) / 2} className={state === "running" ? "text-good" : "text-ink-2"} strokeWidth={1.7} />
      <text x={x} y={y + r + 14} textAnchor="middle" className="fill-ink text-[10.5px]">{l1}</text>
      {l2 && <text x={x} y={y + r + 26} textAnchor="middle" className="fill-ink-3 text-[9.5px]">{l2}</text>}
    </g>
  );
}

/** Square step node of a pipeline. */
function Step({ x, y, icon: I, l1, l2, state, onClick }: { x: number; y: number; icon: Icon; l1: string; l2: string; state: State; onClick?: () => void }) {
  const s = 74;
  return (
    <g opacity={fade(state)} onClick={onClick} className={onClick ? "cursor-pointer" : undefined}>
      {state === "running" && <Glow x={x} y={y} w={s} h={s} r={12} />}
      <rect x={x} y={y} width={s} height={s} rx={12} fill={state === "running" ? "rgb(var(--panel-3))" : "rgb(var(--panel))"} stroke={stroke(state)} strokeWidth={1.5} />
      <I size={28} x={x + 23} y={y + 23} className={state === "running" ? "text-good" : "text-ink"} strokeWidth={1.6} />
      <circle cx={x} cy={y + s / 2} r={4} fill="rgb(var(--line-3))" />
      <circle cx={x + s} cy={y + s / 2} r={4} fill="rgb(var(--line-3))" />
      <text x={x + s / 2} y={y + s + 18} textAnchor="middle" className="fill-ink text-[12px] font-medium">{l1}</text>
      <text x={x + s / 2} y={y + s + 32} textAnchor="middle" className="fill-ink-3 text-[10px]">{l2}</text>
      {state === "done" && <circle cx={x + s - 8} cy={y + 8} r={4} fill="rgb(var(--good))" />}
    </g>
  );
}

/** Pill-shaped agent node with Model / Memory / Tool ports underneath. */
function AgentNode({ cx, y, w, title, sub, state, onClick }: { cx: number; y: number; w: number; title: string; sub: string; state: State; onClick?: () => void }) {
  const h = 50, x = cx - w / 2;
  return (
    <g opacity={fade(state)} onClick={onClick} className="cursor-pointer">
      {state === "running" && <Glow x={x} y={y} w={w} h={h} r={h / 2} />}
      <rect x={x} y={y} width={w} height={h} rx={h / 2} fill={state === "running" ? "rgb(var(--panel-3))" : "rgb(var(--panel))"} stroke={stroke(state)} strokeWidth={1.5} />
      <Bot size={20} x={x + 16} y={y + 15} className={state === "running" ? "text-good" : "text-ink"} strokeWidth={1.7} />
      <text x={x + 44} y={y + 22} className="fill-ink text-[13px] font-medium">{title}</text>
      <text x={x + 44} y={y + 37} className={state === "running" ? "fill-good font-mono text-[9.5px]" : "fill-ink-3 font-mono text-[9.5px]"}>{sub}</text>
    </g>
  );
}

function Group({ x, y, w, h, title, tag }: { x: number; y: number; w: number; h: number; title: string; tag?: string }) {
  return (
    <g>
      <rect x={x} y={y} width={w} height={h} rx={10} fill="rgb(var(--ink) / 0.025)" stroke="rgb(var(--line-2))" />
      <text x={x + 14} y={y + 24} className="fill-ink text-[14px] font-semibold">{title}</text>
      {tag && <text x={x + w - 14} y={y + 24} textAnchor="end" className="fill-ink-3 font-mono text-[9.5px] uppercase tracking-wider">{tag}</text>}
    </g>
  );
}

const split = (n: string): [string, string] => {
  const parts = n.split("_");
  if (parts.length < 2) return [n, ""];
  const k = Math.ceil(parts.length / 2);
  return [parts.slice(0, k).join("_"), parts.slice(k).join("_")];
};

export function AgentFlow({ run, agents, onSelect }: { run?: RunT; agents: AgentT[]; onSelect?: (id: string) => void }) {
  const p = run?.progress;
  const tasks = p?.tasks ?? [];
  const byId = Object.fromEntries(agents.map((a) => [a.id, a]));
  const live = run?.status === "running";
  const planning = stageState(run, ["planning"]);
  const mainState: State = !run ? "idle" : live ? "running" : p?.stage === "failed" ? "failed" : "done";
  const plan = p?.tasks.length ? `${p.waves.length} wave${p.waves.length === 1 ? "" : "s"} · ${p.tasks.length} task${p.tasks.length === 1 ? "" : "s"}` : "per question";

  const spec = (id: string) => {
    const mine = tasks.filter((t) => t.agent === id);
    let state: State = !run ? "idle" : !p || p.stage === "planning" ? "pending" : "skipped";
    if (mine.some((t) => t.status === "failed")) state = "failed";
    else if (mine.some((t) => t.status === "running")) state = "running";
    else if (mine.length && mine.every((t) => t.status === "done")) state = "done";
    else if (mine.length) state = "pending";
    const now = mine.find((t) => t.status === "running")?.step;
    const calls = mine.reduce((n, t) => n + (t.tool_calls ?? t.steps ?? 0), 0);
    const sub = state === "running" ? `→ ${now?.action ?? "thinking…"}` : state === "done" ? `${calls} tool call${calls === 1 ? "" : "s"}` :
      state === "skipped" ? "not needed for this plan" : state === "pending" ? "queued" : "idle";
    return { state, sub, active: now?.state === "running" ? now.action : now?.action, n: mine.length };
  };

  const gw = 291, gy = 330, gh = 300, gap = 12;
  const gx = (i: number) => i * (gw + gap);
  const tools = { x: 690, y: 160 };
  const ry = 690;
  const stepX = [40, 190, 340, 490, 640, 790, 940];
  const sy = ry + 78;
  const st = {
    retrieve: stageState(run, ["gathering"]), evidence: stageState(run, ["gathering"]), draft: stageState(run, ["drafting", "correcting"]),
    explain: stageState(run, ["explaining"]), verify: stageState(run, ["validating", "correcting"]), report: stageState(run, ["reporting"]),
    answer: (!run ? "idle" : p?.stage === "done" ? "done" : p?.stage === "declined" || p?.stage === "blocked" ? "skipped" : "pending") as State,
  };
  const correcting = p?.stage === "correcting";

  return (
    <div className="overflow-x-auto">
      <svg viewBox={`0 0 ${W} ${H}`} className="h-auto w-full min-w-[900px]" role="img" aria-label="Agent workflow">
        <defs>
          <pattern id="af-dots" width="18" height="18" patternUnits="userSpaceOnUse">
            <circle cx="1.2" cy="1.2" r="1" fill="rgb(var(--line-2))" />
          </pattern>
        </defs>
        <rect width={W} height={H} fill="url(#af-dots)" />

        {/* ── Main agent ─────────────────────────────────────────── */}
        <Group x={250} y={10} w={700} h={285} title="Main agent · Orchestrator" tag={run ? (live ? "working" : p?.stage ?? run.status) : "idle"} />
        <g opacity={run?.origin === "trigger" ? 0.45 : 1}>
          <rect x={290} y={70} width={64} height={60} rx={30} fill="rgb(var(--panel))" stroke={run && run.origin !== "trigger" ? "rgb(var(--ink-2))" : "rgb(var(--line-3))"} strokeWidth={1.4} />
          <MessageSquare size={24} x={310} y={88} className="text-ink" strokeWidth={1.7} />
          <text x={322} y={148} textAnchor="middle" className="fill-ink text-[10.5px]">Analyst question</text>
        </g>
        <g opacity={run?.origin === "trigger" ? 1 : 0.45}>
          <rect x={290} y={170} width={64} height={60} rx={30} fill="rgb(var(--panel))" stroke={run?.origin === "trigger" ? "rgb(var(--ink-2))" : "rgb(var(--line-3))"} strokeWidth={1.4} />
          <Zap size={24} x={310} y={188} className="text-ink" strokeWidth={1.7} />
          <text x={322} y={248} textAnchor="middle" className="fill-ink text-[10.5px]">Anomaly trigger</text>
          <text x={322} y={260} textAnchor="middle" className="fill-ink-3 text-[9.5px]">signed, automatic</text>
        </g>
        <Edge d="M354 100 C 400 100, 400 115, 445 115" hot={live && run?.origin !== "trigger"} />
        <Edge d="M354 200 C 400 200, 400 115, 445 115" hot={live && run?.origin === "trigger"} dashed />
        <g onClick={() => onSelect?.("orchestrator")} className="cursor-pointer" opacity={fade(mainState)}>
          {mainState === "running" && <Glow x={445} y={85} w={290} h={60} r={10} />}
          <rect x={445} y={85} width={290} height={60} rx={10} fill="rgb(var(--panel))" stroke={stroke(mainState)} strokeWidth={1.6} />
          <Network size={24} x={460} y={103} className={mainState === "running" ? "text-good" : "text-ink"} strokeWidth={1.7} />
          <text x={496} y={110} className="fill-ink text-[14px] font-semibold">Orchestrator</text>
          <text x={496} y={128} className="fill-ink-3 text-[10.5px]">plans, routes signed messages, decides</text>
          <circle cx={735} cy={115} r={4} fill="rgb(var(--line-3))" />
        </g>
        <Port x={510} y={145} label="Model" />
        <Port x={600} y={145} label="Memory" />
        <Port x={tools.x} y={145} label="Tools" />
        <Edge d="M510 168 L510 196" dashed hot={planning === "running"} />
        <Edge d="M600 168 L600 196" dashed />
        <Sub x={510} y={218} icon={BrainCircuit} l1="Planner LLM" l2="qwen2.5:3b" state={planning === "running" ? "running" : run ? "done" : "idle"} />
        <Sub x={600} y={218} icon={Database} l1="Run memory" l2="Postgres log" state={run ? "done" : "idle"} />
        {/* plan output */}
        <Edge d="M735 115 L790 115" hot={planning === "running"} />
        <g opacity={fade(planning === "running" ? "running" : run ? "done" : "idle")}>
          {planning === "running" && <Glow x={790} y={85} w={140} h={60} r={10} />}
          <rect x={790} y={85} width={140} height={60} rx={10} fill="rgb(var(--panel))" stroke={stroke(planning === "running" ? "running" : run ? "done" : "idle")} strokeWidth={1.5} />
          <text x={804} y={108} className="fill-ink text-[12.5px] font-medium">Task plan (DAG)</text>
          <text x={804} y={126} className="fill-ink-3 font-mono text-[10px]">{plan}</text>
          {p?.source && <text x={804} y={139} className="fill-ink-3 font-mono text-[9px]">by {p.source}</text>}
        </g>
        <text x={860} y={178} textAnchor="middle" className="fill-ink-3 text-[10px]">only the sub-agents the</text>
        <text x={860} y={191} textAnchor="middle" className="fill-ink-3 text-[10px]">plan needs are activated</text>

        {/* ── Sub-agents (the main agent's tools) ───────────────── */}
        {SPECIALISTS.map((s, i) => {
          const x = gx(i), cx = x + gw / 2, info = spec(s.id);
          const specs = (byId[s.id]?.tool_specs ?? []).slice(0, 6);
          const toolPos = (k: number): [number, number] => k < 2 ? [x + 184 + k * 66, gy + 150] : [x + 46 + ((k - 2) % 4) * 66, gy + 238];
          return (
            <g key={s.id}>
              <Edge d={`M${tools.x} 160 C ${tools.x} 260, ${cx} ${gy - 40}, ${cx} ${gy + 42}`} dashed hot={info.state === "running"} />
              <Group x={x} y={gy} w={gw} h={gh} title={`${s.name} sub-agent`} tag={info.n ? `${info.n} task${info.n === 1 ? "" : "s"}` : undefined} />
              <AgentNode cx={cx} y={gy + 42} w={230} title={s.name} sub={info.sub} state={info.state} onClick={() => onSelect?.(s.id)} />
              <Port x={x + 46} y={gy + 104} label="Model" />
              <Port x={x + 115} y={gy + 104} label="Memory" />
              <Port x={x + 219} y={gy + 104} label="Tools" />
              <Sub x={x + 46} y={gy + 150} r={17} icon={BrainCircuit} l1="Reasoner" l2="qwen2.5:3b"
                state={info.state === "running" ? "running" : info.state === "done" ? "done" : info.state === "skipped" ? "skipped" : "idle"} />
              <Sub x={x + 115} y={gy + 150} r={17} icon={Database} l1={s.memory[0]} l2={s.memory[1]} state={info.state === "skipped" ? "skipped" : "idle"} />
              {specs.map((t, k) => {
                const [tx, ty] = toolPos(k);
                const [a, b] = split(t.name);
                const ts: State = info.active === t.name && info.state === "running" ? "running" : info.state === "skipped" ? "skipped" : "idle";
                return (
                  <g key={t.name}>
                    <path d={`M${x + 219} ${gy + 110} C ${x + 219} ${ty - 40}, ${tx} ${ty - 40}, ${tx} ${ty - 17}`} fill="none"
                      stroke={ts === "running" ? GREEN : "rgb(var(--line-2))"} strokeDasharray="3 4" strokeWidth={ts === "running" ? 1.6 : 1} />
                    <Sub x={tx} y={ty} r={17} icon={Search} l1={a} l2={b} state={ts} />
                  </g>
                );
              })}
              {/* evidence flows down into the RAG pipeline */}
              <Edge d={`M${cx} ${gy + gh} C ${cx} ${gy + gh + 30}, ${stepX[0] + 37} ${ry + 10}, ${stepX[0] + 37} ${sy}`} dashed hot={info.state === "running"} />
            </g>
          );
        })}

        {/* ── RAG pipeline ───────────────────────────────────────── */}
        <Group x={0} y={ry} w={W} h={H - ry - 4} title="RAG · retrieve → verify → generate" tag="retrieval from the AIS database · answer by a local LLM" />
        {stepX.slice(0, -1).map((x, i) => (
          <Edge key={i} d={`M${x + 74} ${sy + 37} L${stepX[i + 1]} ${sy + 37}`}
            hot={[st.evidence, st.draft, st.explain, st.verify, st.report, st.answer][i] === "running"} />
        ))}
        <Step x={stepX[0]} y={sy} icon={Search} l1="Retrieve" l2="typed SQL tools" state={st.retrieve} />
        <Step x={stepX[1]} y={sy} icon={BookOpenCheck} l1="Evidence" l2="typed EvidenceItem" state={st.evidence} />
        <Step x={stepX[2]} y={sy} icon={PenLine} l1="Draft claims" l2="Investigation agent" state={st.draft} onClick={() => onSelect?.("investigation")} />
        <Step x={stepX[3]} y={sy} icon={Lightbulb} l1="Explain" l2="Explainability agent" state={st.explain} onClick={() => onSelect?.("explainability")} />
        <Step x={stepX[4]} y={sy} icon={ShieldCheck} l1="Verify" l2="Validator re-runs SQL" state={st.verify} onClick={() => onSelect?.("validator")} />
        <Step x={stepX[5]} y={sy} icon={FileText} l1="Report" l2="Reporting agent" state={st.report} onClick={() => onSelect?.("reporting")} />
        <Step x={stepX[6]} y={sy} icon={Sparkles} l1="Answer" l2="Answer agent" state={st.answer} onClick={() => onSelect?.("answer")} />
        {/* correction loop: failed claims go back to the investigation agent (at most two rounds) */}
        <Edge d={`M${stepX[4] + 37} ${sy} C ${stepX[4] + 37} ${sy - 45}, ${stepX[2] + 37} ${sy - 45}, ${stepX[2] + 37} ${sy}`} dashed hot={correcting}
          label={correcting ? `correcting · round ${p?.round ?? 1}` : "validation_failed · ≤ 2 rounds"} lx={(stepX[2] + stepX[4]) / 2 + 37} ly={sy - 42} />
        {/* output */}
        <Edge d={`M${stepX[6] + 74} ${sy + 37} L${1110} ${sy + 37}`} hot={false} />
        <g opacity={fade(st.answer)}>
          <rect x={1110} y={sy + 15} width={74} height={44} rx={22} fill="rgb(var(--panel))" stroke={stroke(st.answer)} strokeWidth={1.4} />
          <text x={1147} y={sy + 34} textAnchor="middle" className="fill-ink text-[10.5px]">Grounded</text>
          <text x={1147} y={sy + 47} textAnchor="middle" className="fill-ink text-[10.5px]">answer</text>
        </g>
        {/* sub-nodes: knowledge source, validator's database, the answer model */}
        <Port x={stepX[0] + 37} y={sy + 120} label="" />
        <Edge d={`M${stepX[0] + 37} ${sy + 110} L${stepX[0] + 37} ${sy + 128}`} dashed />
        <Sub x={stepX[0] + 37} y={sy + 155} icon={Database} l1="AIS database" l2="tracks · warnings · ports" state={st.retrieve === "running" ? "running" : "idle"} />
        <Edge d={`M${stepX[4] + 37} ${sy + 110} L${stepX[4] + 37} ${sy + 133}`} dashed hot={st.verify === "running"} />
        <Sub x={stepX[4] + 37} y={sy + 155} icon={Database} l1="Same database" l2="each claim re-queried" state={st.verify === "running" ? "running" : "idle"} />
        <Port x={stepX[6] + 37} y={sy + 120} label="" />
        <Edge d={`M${stepX[6] + 37} ${sy + 110} L${stepX[6] + 37} ${sy + 133}`} dashed />
        <Sub x={stepX[6] + 37} y={sy + 155} icon={BrainCircuit} l1="Local LLM" l2="qwen2.5:3b · Ollama" state={st.answer === "done" ? "done" : "idle"} />
        <text x={stepX[2] + 37} y={sy + 150} className="fill-ink-3 text-[10.5px]">
          <tspan x={stepX[2] - 10} dy={0}>The LLM sees only facts the validator verified;</tspan>
          <tspan x={stepX[2] - 10} dy={15}>every number in its answer must cite one of them.</tspan>
        </text>
      </svg>
    </div>
  );
}
