import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Activity, ArrowRight, Bot, Cpu, Database, FileSearch, Fingerprint, Play, Radio, ShieldCheck, Workflow, Zap } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, fmt, type Envelope, type S } from "../api";
import { BarSpark, Card, CardHeader, CountUp, Empty, ErrorBox, Spinner, StatusPill } from "../ui";

type Activity = S["AgentActivity"];
type AgentT = S["Agent"];
type EventT = S["AgentEvent"];
type RunT = S["AgentRun"];

// Pipeline picture: x by stage, y by lane. The orchestrator is a hub: every message goes through it.
const W = 1000, H = 380, NW = 132, NH = 50;
const POS: Record<string, [number, number]> = {
  orchestrator: [80, 190], planner: [235, 70], fleet: [395, 70],
  data_quality: [395, 170], analytics: [395, 245], route_intelligence: [395, 320],
  investigation: [560, 190], explainability: [700, 190], validator: [840, 190], reporting: [930, 300],
};
// Logical flow of work (each hop is still a signed request/reply through the orchestrator).
const FLOW: [string, string][] = [
  ["orchestrator", "planner"], ["planner", "fleet"], ["fleet", "investigation"],
  ["orchestrator", "data_quality"], ["orchestrator", "analytics"], ["orchestrator", "route_intelligence"],
  ["data_quality", "investigation"], ["analytics", "investigation"], ["route_intelligence", "investigation"],
  ["investigation", "explainability"], ["explainability", "validator"], ["validator", "reporting"],
];
const SAMPLES = ["Which ships are the fastest right now?", "How busy is the North Sea?",
  "What are the riskiest tankers in the Mediterranean?", "Any ship-to-ship transfers this week?"];
const HOT_MS = 6000;

function useActivity() {
  return useQuery({
    queryKey: ["agent-activity"], refetchInterval: 2000, refetchIntervalInBackground: false,
    queryFn: () => api<Envelope<Activity>>("/agents/activity", { query: { limit: 80 } }),
  });
}

/** Agents that sent or received a message in the last few seconds, by the server's clock. */
function recentAgents(events: EventT[], now: string): Map<string, number> {
  const t = new Date(now).getTime();
  const hot = new Map<string, number>();
  for (const e of events) {
    const age = t - new Date(e.ts).getTime();
    if (age > HOT_MS) break;
    for (const a of [e.sender, e.recipient]) if (!hot.has(a)) hot.set(a, age);
  }
  return hot;
}

function Pipeline({ agents, events, now, selected, onSelect }: {
  agents: AgentT[]; events: EventT[]; now: string; selected: string; onSelect: (id: string) => void;
}) {
  const hot = recentAgents(events, now);
  const byId = Object.fromEntries(agents.map((a) => [a.id, a]));
  const active = (id: string) => byId[id]?.state === "working" || (hot.get(id) ?? Infinity) < 2500;
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="h-auto w-full" role="img" aria-label="Agent pipeline">
      <defs>
        <marker id="arr" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto">
          <path d="M0 0L8 4L0 8z" fill="#52525b" />
        </marker>
        <marker id="arr-hot" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto">
          <path d="M0 0L8 4L0 8z" fill="#ededef" />
        </marker>
      </defs>
      {/* lanes */}
      <rect x={160} y={36} width={320} height={68} fill="rgba(255,255,255,0.02)" stroke="#26262c" strokeDasharray="3 5" />
      <text x={168} y={30} className="fill-[#71717a] font-mono text-[10px] uppercase tracking-[0.14em]">Fleet questions</text>
      <rect x={322} y={136} width={158} height={222} fill="rgba(255,255,255,0.02)" stroke="#26262c" strokeDasharray="3 5" />
      <text x={330} y={130} className="fill-[#71717a] font-mono text-[10px] uppercase tracking-[0.14em]">Ship questions</text>
      <text x={500} y={30} className="fill-[#71717a] font-mono text-[10px] uppercase tracking-[0.14em]">Shared: draft · explain · verify · report</text>
      {FLOW.map(([a, b]) => {
        const [x1, y1] = POS[a], [x2, y2] = POS[b];
        const on = active(b) && (active(a) || a === "orchestrator");
        const sx = x1 + NW / 2, ex = x2 - NW / 2 - 4;
        const path = b === "reporting" ? `M${x1} ${y1 + NH / 2} C ${x1} ${y2}, ${x1} ${y2}, ${ex} ${y2}`
          : `M${sx} ${y1} C ${(sx + ex) / 2} ${y1}, ${(sx + ex) / 2} ${y2}, ${ex} ${y2}`;
        return (
          <g key={`${a}-${b}`}>
            <path d={path} fill="none" stroke={on ? "#ededef" : "#34343c"} strokeWidth={on ? 1.6 : 1}
              markerEnd={`url(#${on ? "arr-hot" : "arr"})`} className={on ? "flow-line" : undefined} />
          </g>
        );
      })}
      {agents.map((a) => {
        const p = POS[a.id];
        if (!p) return null;
        const working = a.state === "working";
        const isHot = (hot.get(a.id) ?? Infinity) < HOT_MS;
        const sel = selected === a.id;
        return (
          <g key={a.id} transform={`translate(${p[0] - NW / 2} ${p[1] - NH / 2})`} onClick={() => onSelect(a.id)}
            className="cursor-pointer" role="button" aria-label={`${a.name}: ${a.state}`}>
            {working && <rect x={-5} y={-5} width={NW + 10} height={NH + 10} fill="none" stroke="#ededef" strokeOpacity={0.5} className="animate-pulse" />}
            <rect width={NW} height={NH} fill={working ? "#1b1b20" : "#0f0f12"}
              stroke={sel ? "#ededef" : working || isHot ? "#a1a1aa" : "#34343c"} strokeWidth={sel ? 1.6 : 1} />
            <circle cx={12} cy={15} r={3.5} fill={working ? "#22c55e" : isHot ? "#a1a1aa" : "#3f3f46"}>
              {working && <animate attributeName="opacity" values="1;0.3;1" dur="1s" repeatCount="indefinite" />}
            </circle>
            <text x={22} y={19} className="fill-[#ededef] text-[12.5px] font-medium">{a.name}</text>
            <text x={12} y={38} className="fill-[#71717a] font-mono text-[9.5px] uppercase tracking-wider">
              {working ? "working…" : a.stats.avg_ms != null ? `avg ${fmt.num(a.stats.avg_ms, 0)} ms` : "idle"}
            </text>
          </g>
        );
      })}
    </svg>
  );
}

const STATUS_TONE: Record<string, "good" | "warning" | "critical" | "muted"> = {
  validated: "good", running: "muted", unanswered: "warning", blocked: "critical", failed: "critical",
};

function RunCard({ r }: { r: RunT }) {
  const done = r.steps.filter((s) => s.done).length;
  return (
    <Link to={`/investigations/${r.id}`} className="block border border-line bg-panel-2 p-3 transition-colors hover:border-line-2">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 text-[13px] leading-snug text-ink">{r.question ?? "Ship investigation"}</div>
        <StatusPill tone={STATUS_TONE[r.status] ?? "muted"} pulse={r.status === "running"}>{r.status}</StatusPill>
      </div>
      <div className="mt-2 flex gap-[3px]" aria-label={`${done} of ${r.steps.length} steps done`}>
        {r.steps.map((s, i) => (
          <span key={i} title={`${s.agent} · ${s.kind}`}
            className={clsx("h-1.5 flex-1", s.done ? "bg-ink/70" : "animate-pulse bg-good")} />
        ))}
        {r.steps.length === 0 && <span className="h-1.5 flex-1 bg-line" />}
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[10.5px] uppercase tracking-wider text-ink-3">
        <span>{r.mode ?? "—"}</span>
        <span>{r.steps.length} hops</span>
        {r.duration_s != null && <span>{fmt.num(r.duration_s, 1)} s</span>}
        {r.verified != null && <span className="text-good">{r.verified} verified</span>}
        <span>{fmt.ago(r.created_at)}</span>
      </div>
      {r.working.length > 0 && <div className="mt-1.5 text-[11.5px] text-good">Working: {r.working.join(", ")}</div>}
    </Link>
  );
}

function AgentDetail({ a, links }: { a: AgentT; links: S["AgentLink"][] }) {
  const talks = links.filter((l) => l.target === a.id || l.source === a.id);
  return (
    <div>
      <div className="flex items-start justify-between gap-3">
        <div>
          <div className="text-[17px] font-medium text-ink">{a.name}</div>
          <div className="label mt-1">{a.lane === "both" ? "every question" : a.lane === "fleet" ? "fleet questions" : "ship questions"} · stage {a.stage + 1}</div>
        </div>
        <StatusPill tone={a.state === "working" ? "good" : "muted"} pulse={a.state === "working"}>{a.state}</StatusPill>
      </div>
      <p className="mt-3 text-[13.5px] leading-relaxed text-ink-2">{a.role}</p>
      <div className="mt-4 grid grid-cols-3 gap-px bg-line">
        {[
          ["Runs · 24 h", fmt.int(a.stats.runs_24h)], ["Avg time", a.stats.avg_ms != null ? `${fmt.num(a.stats.avg_ms, 0)} ms` : "—"],
          ["p95 time", a.stats.p95_ms != null ? `${fmt.num(a.stats.p95_ms, 0)} ms` : "—"],
          ["Messages · 24 h", fmt.int(a.stats.messages_24h)], ["Errors · 24 h", fmt.int(a.stats.errors_24h)],
          ["Tool calls / run", a.stats.tool_calls_avg != null ? fmt.num(a.stats.tool_calls_avg, 1) : "—"],
        ].map(([k, v]) => (
          <div key={k} className="bg-panel p-3"><div className="num text-[18px] text-ink">{v}</div><div className="label mt-1">{k}</div></div>
        ))}
      </div>
      <dl className="mt-4 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-[12.5px]">
        <dt className="label pt-0.5">Reads</dt><dd className="text-ink-2">{a.tools.length ? a.tools.join(", ") : "only the messages it receives"}</dd>
        <dt className="label pt-0.5">Limits</dt><dd className="text-ink-2">{a.quota ?? "—"} tool calls per run · {a.timeout_s ?? "—"} s timeout</dd>
        <dt className="label pt-0.5">Talks to</dt><dd className="text-ink-2">{a.id === "orchestrator" ? `${talks.length} agents, by signed request and reply` : "the orchestrator only (signed replies)"}</dd>
        <dt className="label pt-0.5">Last active</dt><dd className="text-ink-2">{fmt.ago(a.last_active)}</dd>
      </dl>
    </div>
  );
}

function EventRow({ e, fresh }: { e: EventT; fresh: boolean }) {
  const rejected = e.status.startsWith("rejected");
  return (
    <div className={clsx("grid grid-cols-[70px_1fr_auto] items-center gap-3 border-b border-line px-1 py-1.5 font-mono text-[11.5px]", fresh && "animate-rise")}>
      <span className="text-ink-3">{new Date(e.ts).toLocaleTimeString("en-GB")}</span>
      <span className="min-w-0 truncate text-ink-2">
        <span className="text-ink">{e.sender}</span> <ArrowRight size={11} className="inline text-ink-3" /> <span className="text-ink">{e.recipient}</span>
        <span className="ml-2 text-ink-3">{e.kind}</span>
        {e.investigation && <span className="ml-2 text-ink-3">#{e.investigation.slice(0, 6)}</span>}
      </span>
      <span className={clsx("flex items-center gap-1", rejected ? "text-critical" : "text-good")} title={e.payload_sha256 ?? ""}>
        <Fingerprint size={11} />{rejected ? "rejected" : `signed ${e.payload_sha256?.slice(0, 6) ?? ""}`}
      </span>
    </div>
  );
}

const KIND_ICON = { ingestion: Radio, spark: Zap, analytics: Activity, ml: Cpu } as const;
const KIND_LABEL = { ingestion: "Ingestion", spark: "Stream processing", analytics: "Analytics", ml: "Machine learning" } as const;

function DataAgents({ items }: { items: S["DataAgent"][] }) {
  // Columns: ingestion | stream processing + machine learning | analytics (two wide).
  const cols = [["ingestion"], ["spark", "ml"], ["analytics"]] as const;
  return (
    <div className="grid gap-5 lg:grid-cols-4">
      {cols.map((kinds) => (
        <div key={kinds.join()} className={clsx("space-y-5", kinds[0] === "analytics" && "lg:col-span-2")}>
          {kinds.map((k) => <DataGroup key={k} k={k} items={items.filter((d) => d.kind === k)} />)}
        </div>
      ))}
    </div>
  );
}

function DataGroup({ k, items }: { k: keyof typeof KIND_ICON; items: S["DataAgent"][] }) {
  if (!items.length) return null;
  const Icon = KIND_ICON[k];
  return (
    <div>
      <div className="label mb-2 flex items-center gap-2"><Icon size={13} />{KIND_LABEL[k]}</div>
      <div className={clsx("grid gap-2", k === "analytics" && "sm:grid-cols-2")}>
        {items.map((d) => (
          <div key={d.id} className="border border-line bg-panel-2 p-3" title={d.role}>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[13px] font-medium text-ink">{d.name}</span>
              <StatusPill tone={d.state === "ok" ? "good" : d.state === "late" ? "warning" : d.state === "error" ? "critical" : "muted"} pulse={d.state === "ok"}>
                {d.state === "ok" ? "running" : d.state}
              </StatusPill>
            </div>
            <p className="mt-1 text-[11.5px] leading-snug text-ink-3">{d.role}</p>
            <div className={clsx("mt-2 line-clamp-2 break-words font-mono text-[10.5px] uppercase tracking-wider", d.state === "error" ? "text-critical" : "text-ink-3")}
              title={d.detail ?? undefined}>
              {fmt.ago(d.last_active)}{d.detail ? ` · ${d.detail}` : ""}
            </div>
            {d.durations_s.length > 1 && (
              <div className="mt-2 flex items-end gap-2">
                <BarSpark values={d.durations_s} className="h-6" />
                <span className="font-mono text-[9.5px] uppercase tracking-wider text-ink-3">run times</span>
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}

const HOW = [
  { icon: Workflow, title: "Route", text: "The orchestrator reads the question and sends it down the fleet lane or the ship lane." },
  { icon: Database, title: "Gather", text: "Specialist agents query the database with read-only tools, inside tool-call quotas and timeouts." },
  { icon: ShieldCheck, title: "Verify", text: "The validator re-checks every claim with its own queries. One mismatch blocks the whole report." },
  { icon: FileSearch, title: "Report", text: "Reporting writes the plain-language answer. Questions no tool can check are declined, not guessed." },
];

export default function Agents() {
  const q = useActivity();
  const qc = useQueryClient();
  const nav = useNavigate();
  const [selected, setSelected] = useState("orchestrator");
  const [onlySelected, setOnlySelected] = useState(false);
  const [seenTop, setSeenTop] = useState(0);
  const demo = useMutation({
    mutationFn: (question: string) => api<Envelope<S["InvestigationOut"]>>("/investigations", {
      method: "POST", body: JSON.stringify({ question, window: "24h" }) }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["agent-activity"] }); qc.invalidateQueries({ queryKey: ["investigations"] }); },
  });
  const d = q.data?.data;
  const topId = d?.events[0]?.id ?? 0;
  useEffect(() => { const t = setTimeout(() => setSeenTop(topId), 1200); return () => clearTimeout(t); }, [topId]);
  const events = useMemo(() => (d?.events ?? []).filter((e) => !onlySelected || e.sender === selected || e.recipient === selected), [d, onlySelected, selected]);

  if (q.isLoading) return <Spinner label="Connecting to the agents" />;
  if (q.error) return <ErrorBox error={q.error} />;
  if (!d) return null;
  const working = d.agents.filter((a) => a.state === "working").length;
  const healthy = d.data_agents.filter((x) => x.state === "ok").length;
  const sel = d.agents.find((a) => a.id === selected) ?? d.agents[0];
  const st = d.totals.by_status_24h;

  return (
    <div className="space-y-5">
      <div className="stagger grid grid-cols-2 gap-px border border-line bg-line sm:grid-cols-3 xl:grid-cols-6">
        {[
          { k: "Investigation agents", v: <CountUp value={d.agents.length} />, s: working ? `${working} working now` : "all idle, waiting for a question", hot: working > 0 },
          { k: "Signed messages · 1 h", v: <CountUp value={d.totals.messages_1h} />, s: `${fmt.int(d.totals.messages_24h)} in 24 h` },
          { k: "Investigations · 24 h", v: <CountUp value={d.totals.investigations_24h} />, s: `${st.validated ?? 0} answered · ${st.unanswered ?? 0} declined · ${(st.blocked ?? 0) + (st.failed ?? 0)} stopped` },
          { k: "Avg answer time", v: d.totals.avg_pipeline_s != null ? <><CountUp value={d.totals.avg_pipeline_s} decimals={1} /><span className="text-[14px] text-ink-3"> s</span></> : "—", s: "question to verified report" },
          { k: "Rejected messages · 24 h", v: <CountUp value={d.totals.rejected_24h} />, s: d.totals.rejected_24h ? "failed signature or allow-list" : "every message verified" },
          { k: "Data agents running", v: <>{healthy}<span className="text-[14px] text-ink-3"> / {d.data_agents.length}</span></>, s: "always on, feeding the database" },
        ].map((t, i) => (
          <div key={t.k} style={{ "--i": i } as React.CSSProperties} className="bg-panel p-4">
            <div className="label flex items-center gap-1.5">{t.hot && <span className="live-dot" />}{t.k}</div>
            <div className="num mt-2 text-[26px] text-ink">{t.v}</div>
            <div className="mt-1 text-[11.5px] text-ink-3">{t.s}</div>
          </div>
        ))}
      </div>

      <div className="grid gap-5 xl:grid-cols-12">
        <Card className="xl:col-span-8">
          <CardHeader icon={<Bot size={13} />} title="Investigation agents · live"
            sub="Each box is an agent. It lights up while working and the arrows pulse as signed messages pass. Click an agent for details."
            right={<StatusPill tone={working ? "good" : "muted"} pulse={!!working}>{working ? `${working} working` : "idle"}</StatusPill>} />
          <Pipeline agents={d.agents} events={d.events} now={d.now} selected={selected} onSelect={setSelected} />
          <div className="insight mt-4 flex-wrap justify-between">
            <span className="text-ink-3">All messages go through the orchestrator, signed with a per-agent key; the arrows show the order of work.</span>
            <div className="flex flex-wrap gap-1.5">
              {SAMPLES.slice(0, 2).map((s) => (
                <button key={s} className="link-btn" disabled={demo.isPending} onClick={() => demo.mutate(s)}><Play size={11} />{s}</button>
              ))}
              <button className="link-btn" onClick={() => nav("/investigations")}>Ask your own<ArrowRight size={11} /></button>
            </div>
          </div>
          {demo.error && <div className="mt-3"><ErrorBox error={demo.error} /></div>}
        </Card>
        <Card className="xl:col-span-4">
          <CardHeader icon={<Activity size={13} />} title="Investigations in flight" sub="The latest runs and which agents they used" />
          <div className="max-h-[420px] space-y-2 overflow-y-auto pr-1">
            {d.runs.length ? d.runs.map((r) => <RunCard key={r.id} r={r} />) : <Empty>No investigations yet. Start one to watch the agents work.</Empty>}
          </div>
        </Card>
      </div>

      <div className="grid gap-5 xl:grid-cols-12">
        <Card className="xl:col-span-5">
          <CardHeader icon={<Cpu size={13} />} title="Agent" sub="What it does, what it may touch, how it performs" />
          {sel && <AgentDetail a={sel} links={d.links} />}
          <div className="mt-4 flex flex-wrap gap-1">
            {d.agents.map((a) => (
              <button key={a.id} onClick={() => setSelected(a.id)} className={clsx("chip", a.id === selected && "chip-active")}>{a.name}</button>
            ))}
          </div>
        </Card>
        <Card className="xl:col-span-7">
          <CardHeader icon={<Fingerprint size={13} />} title="Message stream"
            sub="Every message between agents, as written to the tamper-evident audit log"
            right={<button className={clsx("chip", onlySelected && "chip-active")} onClick={() => setOnlySelected((v) => !v)}>{onlySelected ? `Only ${sel?.name}` : "All agents"}</button>} />
          <div className="max-h-[380px] overflow-y-auto">
            {events.length ? events.map((e) => <EventRow key={e.id} e={e} fresh={e.id > seenTop} />) : <Empty>No messages yet.</Empty>}
          </div>
        </Card>
      </div>

      <Card>
        <CardHeader icon={<Radio size={13} />} title="Data agents · always on"
          sub="They collect and analyse the live feed around the clock; the investigation agents read what they produce" />
        <DataAgents items={d.data_agents} />
      </Card>

      <Card>
        <CardHeader icon={<ShieldCheck size={13} />} title="How the agents work together" />
        <ol className="grid gap-px bg-line sm:grid-cols-2 xl:grid-cols-4">
          {HOW.map((h, i) => (
            <li key={h.title} className="bg-panel p-4">
              <div className="flex items-center gap-2"><span className="font-mono text-[11px] text-ink-3">0{i + 1}</span><h.icon size={15} className="text-ink-2" /><span className="text-[14px] font-medium text-ink">{h.title}</span></div>
              <p className="mt-2 text-[12.5px] leading-relaxed text-ink-2">{h.text}</p>
            </li>
          ))}
        </ol>
        <div className="insight mt-4">Zero trust between agents: signed messages, an allow-list of who may talk to whom, replay protection, and a hash-chained audit log.</div>
      </Card>
    </div>
  );
}
