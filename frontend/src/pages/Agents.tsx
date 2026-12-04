import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Activity, ArrowRight, Bot, Cpu, Database, FileSearch, Fingerprint, GitBranch, Play, Radio, RotateCcw, ShieldCheck, Zap } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, fmt, type Envelope, type S } from "../api";
import { AgentFlow } from "../components/AgentFlow";
import { StepFeed } from "../components/LiveDag";
import { BarSpark, Card, CardHeader, CountUp, Empty, ErrorBox, Spinner, StatusPill } from "../ui";

type Activity = S["AgentActivity"];
type AgentT = S["Agent"];
type EventT = S["AgentEvent"];
type RunT = S["AgentRun"];
type TriggerT = S["AgentTrigger"];

const SAMPLES = ["Which ships are the fastest right now?", "How busy is the North Sea?",
  "What are the riskiest tankers in the Mediterranean?", "Any ship-to-ship transfers this week?"];

function useActivity() {
  return useQuery({
    queryKey: ["agent-activity"], refetchInterval: 2000, refetchIntervalInBackground: false,
    queryFn: () => api<Envelope<Activity>>("/agents/activity", { query: { limit: 80 } }),
  });
}

const STATUS_TONE: Record<string, "good" | "warning" | "critical" | "muted"> = {
  validated: "good", running: "muted", unanswered: "warning", blocked: "critical", failed: "critical",
};

const STAGE_LABEL: Record<string, string> = {
  planning: "Planning the checks", gathering: "Specialists gathering evidence", drafting: "Drafting claims",
  explaining: "Explaining warnings", validating: "Validator re-running queries", correcting: "Correcting failed claims",
  reporting: "Writing the report", done: "Verified and released", declined: "Declined: not answerable from AIS",
  blocked: "Withheld by the validator", failed: "Failed",
};

function RunCard({ r, active, onSelect }: { r: RunT; active: boolean; onSelect: () => void }) {
  const done = r.steps.filter((s) => s.done).length;
  return (
    <div role="button" tabIndex={0} onClick={onSelect} onKeyDown={(e) => { if (e.key === "Enter") onSelect(); }}
      className={clsx("block cursor-pointer border bg-panel-2 p-3 transition-colors hover:border-line-2", active ? "border-ink/70" : "border-line")}>
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0 text-[13px] leading-snug text-ink">
          {r.origin === "trigger" && <Zap size={12} className="mr-1 inline text-brand-500" aria-label="Automatic brief" />}
          {r.question ?? "Ship investigation"}
        </div>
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
        <span>{r.origin === "trigger" ? "auto brief" : r.mode ?? "—"}</span>
        {r.plan_source && <span title="Who wrote the task plan">plan: {r.plan_source}</span>}
        <span>{r.steps.length} hops</span>
        {r.repairs > 0 && <span className="text-warning">{r.repairs} fix round{r.repairs === 1 ? "" : "s"}</span>}
        {r.duration_s != null && <span>{fmt.num(r.duration_s, 1)} s</span>}
        {r.verified != null && <span className="text-good">{r.verified} verified</span>}
        <span>{fmt.ago(r.created_at)}</span>
      </div>
      <div className="mt-1.5 flex items-center justify-between gap-2 text-[11.5px]">
        <span className={r.status === "running" ? "text-good" : "text-ink-3"}>{STAGE_LABEL[r.progress?.stage ?? ""] ?? (r.working.length ? `Working: ${r.working.join(", ")}` : "")}</span>
        <Link to={`/investigations/${r.id}`} onClick={(e) => e.stopPropagation()} className="shrink-0 text-ink-3 underline hover:text-ink">report</Link>
      </div>
    </div>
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
      {a.tool_specs.length > 0 && (
        <div className="mt-4">
          <div className="label mb-1.5">Typed tools · picked one at a time, inside the quota</div>
          <ul className="space-y-1">
            {a.tool_specs.map((t) => (
              <li key={t.name} className="border border-line bg-panel-2 px-2.5 py-1.5">
                <div className="flex items-center justify-between gap-2">
                  <code className="truncate font-mono text-[11.5px] text-ink">{t.signature}</code>
                  <span className="shrink-0 font-mono text-[10px] uppercase tracking-wider text-ink-3">{t.core ? "always first · " : ""}cost {t.cost}</span>
                </div>
                <div className="mt-0.5 text-[11.5px] leading-snug text-ink-3">{t.doc}</div>
              </li>
            ))}
          </ul>
        </div>
      )}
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
            {d.triggers.length > 0 && (
              <div className="mt-1.5 flex flex-wrap items-center gap-1 text-[10.5px] text-brand-500" title="Severe findings of these types send a signed trigger to the orchestrator, which runs an automatic brief">
                <Zap size={11} />can trigger: {d.triggers.map((t) => fmt.label(t)).join(", ")}
              </div>
            )}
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
  { icon: GitBranch, title: "Plan", text: "The planner turns the question into a task graph from the agents' contracts. The local model writes it, a schema checks it before anything is sent, and rules fill any gap." },
  { icon: Database, title: "Gather", text: "Each specialist runs a short tool loop: pick a typed tool, read the result, decide the next step. It stops early when nothing is left to check, or at its quota." },
  { icon: RotateCcw, title: "Verify and correct", text: "The validator re-runs each evidence item's registered query. A mismatch goes back with the exact discrepancy; the claim is re-queried or dropped, at most twice." },
  { icon: FileSearch, title: "Report", text: "Reporting writes the plain-language answer from verified claims only. Questions no tool can check are declined, not guessed." },
  { icon: Zap, title: "Trigger", text: "When a data agent records a severe finding it sends a signed trigger. The orchestrator runs the checks on its own and posts a pre-verified brief." },
];

const TRIGGER_TONE: Record<string, "good" | "warning" | "critical" | "muted"> = {
  done: "good", running: "muted", pending: "muted", skipped: "warning", rejected: "critical", failed: "critical",
};

function Triggers({ items }: { items: TriggerT[] }) {
  if (!items.length) return <Empty>No triggers yet. A data agent sends one when it records a high-severity dark period, position jump, identity conflict or rendezvous.</Empty>;
  return (
    <div className="max-h-[360px] space-y-1.5 overflow-y-auto pr-1">
      {items.map((t) => {
        const body = (
          <>
            <div className="flex items-center justify-between gap-2">
              <div className="min-w-0 truncate text-[13px] text-ink">
                <Zap size={12} className="mr-1 inline text-brand-500" />{t.vessel_name ?? `MMSI ${t.mmsi}`}
                <span className="ml-1.5 text-ink-3">{fmt.label(t.anomaly_type)}{t.severity ? ` · ${t.severity}` : ""}</span>
              </div>
              <StatusPill tone={TRIGGER_TONE[t.status] ?? "muted"} pulse={t.status === "running"}>{t.status === "done" ? "briefed" : t.status}</StatusPill>
            </div>
            <div className="mt-1 font-mono text-[10.5px] uppercase tracking-wider text-ink-3">
              from {t.sender_name} · {fmt.ago(t.created_at)}{t.investigation_status ? ` · report ${t.investigation_status}` : ""}
            </div>
            {(t.reason || t.status_detail) && <div className="mt-0.5 text-[11.5px] text-ink-3">{[t.reason, t.status_detail].filter(Boolean).join(" · ")}</div>}
          </>
        );
        return t.investigation_id
          ? <Link key={t.id} to={`/investigations/${t.investigation_id}`} className="block border border-line bg-panel-2 p-2.5 hover:border-line-2">{body}</Link>
          : <div key={t.id} className="border border-line bg-panel-2 p-2.5">{body}</div>;
      })}
    </div>
  );
}

export default function Agents() {
  const q = useActivity();
  const qc = useQueryClient();
  const nav = useNavigate();
  const [selected, setSelected] = useState("orchestrator");
  const [onlySelected, setOnlySelected] = useState(false);
  const [seenTop, setSeenTop] = useState(0);
  const [runId, setRunId] = useState<string | null>(null);  // null: follow the newest running run
  const demo = useMutation({
    mutationFn: (question: string) => api<Envelope<S["InvestigationOut"]>>("/investigations", {
      method: "POST", body: JSON.stringify({ question, window: "24h" }) }),
    onSuccess: (r) => { setRunId(r.data.id); qc.invalidateQueries({ queryKey: ["agent-activity"] }); qc.invalidateQueries({ queryKey: ["investigations"] }); },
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
  const run = d.runs.find((r) => r.id === runId) ?? d.runs.find((r) => r.status === "running") ?? d.runs[0];

  return (
    <div className="space-y-5">
      <div className="stagger grid grid-cols-2 gap-px border border-line bg-line sm:grid-cols-3 xl:grid-cols-6">
        {[
          { k: "Investigation agents", v: <CountUp value={d.agents.length} />, s: working ? `${working} working now` : "all idle, waiting for a question", hot: working > 0 },
          { k: "Signed messages · 1 h", v: <CountUp value={d.totals.messages_1h} />, s: `${fmt.int(d.totals.messages_24h)} in 24 h · ${d.totals.rejected_24h ? `${fmt.int(d.totals.rejected_24h)} rejected` : "none rejected"}` },
          { k: "Investigations · 24 h", v: <CountUp value={d.totals.investigations_24h} />, s: `${st.validated ?? 0} answered · ${st.unanswered ?? 0} declined · ${(st.blocked ?? 0) + (st.failed ?? 0)} stopped` },
          { k: "Avg answer time", v: d.totals.avg_pipeline_s != null ? <><CountUp value={d.totals.avg_pipeline_s} decimals={1} /><span className="text-[14px] text-ink-3"> s</span></> : "—", s: "question to verified report" },
          { k: "Automatic briefs · 24 h", v: <CountUp value={d.totals.auto_briefs_24h} />, s: `from ${fmt.int(d.totals.triggers_24h)} signed trigger${d.totals.triggers_24h === 1 ? "" : "s"}` },
          { k: "Data agents running", v: <>{healthy}<span className="text-[14px] text-ink-3"> / {d.data_agents.length}</span></>, s: "always on, feeding the database" },
        ].map((t, i) => (
          <div key={t.k} style={{ "--i": i } as React.CSSProperties} className="bg-panel p-4">
            <div className="label flex items-center gap-1.5">{t.hot && <span className="live-dot" />}{t.k}</div>
            <div className="num mt-2 text-[26px] text-ink">{t.v}</div>
            <div className="mt-1 text-[11.5px] text-ink-3">{t.s}</div>
          </div>
        ))}
      </div>

      <Card>
        <CardHeader icon={<GitBranch size={13} />} title="Agent workflow · live"
          sub={run ? `“${run.question ?? "Ship investigation"}” — ${STAGE_LABEL[run.progress?.stage ?? ""] ?? run.status}` : "Start an investigation to watch the agents work"}
          right={run && <StatusPill tone={STATUS_TONE[run.status] ?? "muted"} pulse={run.status === "running"}>{run.status}</StatusPill>} />
        <AgentFlow run={run} agents={d.agents} onSelect={setSelected} />
        <div className="insight mt-4 flex-wrap justify-between">
          <span className="text-ink-3">Green: working now, with the tool being called. Faded: not needed by this plan. Click an agent for its details.</span>
          <div className="flex flex-wrap gap-1.5">
            {SAMPLES.slice(0, 2).map((s) => (
              <button key={s} className="link-btn" disabled={demo.isPending} onClick={() => demo.mutate(s)}><Play size={11} />{s}</button>
            ))}
            <button className="link-btn" onClick={() => nav("/investigations")}>Ask your own<ArrowRight size={11} /></button>
          </div>
        </div>
        {demo.error && <div className="mt-3"><ErrorBox error={demo.error} /></div>}
      </Card>

      <div className="grid gap-5 xl:grid-cols-12">
        <Card className="xl:col-span-4">
          <CardHeader icon={<Activity size={13} />} title="Investigations in flight" sub="Click one to show it above; the newest running one is followed" />
          <div className="max-h-[520px] space-y-2 overflow-y-auto pr-1">
            {d.runs.length ? d.runs.map((r) => <RunCard key={r.id} r={r} active={r.id === run?.id} onSelect={() => setRunId(r.id)} />)
              : <Empty>No investigations yet. Start one to watch the agents work.</Empty>}
          </div>
        </Card>
        <Card className="xl:col-span-8">
          <CardHeader icon={<Bot size={13} />} title="Sub-agents at work" sub="Each sub-agent's reasoning loop: which tool it called, why, and what it found"
            right={<StatusPill tone={working ? "good" : "muted"} pulse={!!working}>{working ? `${working} working` : "idle"}</StatusPill>} />
          {run ? <StepFeed run={run} /> : <Empty>No investigations yet.</Empty>}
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
          <div className="max-h-[420px] overflow-y-auto">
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
        <CardHeader icon={<Zap size={13} />} title="Autonomous triggers"
          sub="Signed events from the data agents. The orchestrator checks the signature and its rate limits, then runs data quality, route intelligence and analytics, validates and posts a brief." />
        <Triggers items={d.triggers} />
      </Card>

      <Card>
        <CardHeader icon={<ShieldCheck size={13} />} title="How the agents work together" />
        <ol className="grid gap-px bg-line sm:grid-cols-2 xl:grid-cols-5">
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
