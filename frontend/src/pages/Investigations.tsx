import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { AlertTriangle, BadgeCheck, Bot, ChevronDown, CircleCheck, CircleSlash, Download, FileSearch, Info, Loader2, RefreshCw, ShieldCheck, Sparkles, Zap } from "lucide-react";
import { Fragment, useEffect, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, fmt, type Envelope, type S } from "../api";
import InvestigationMap from "../components/InvestigationMap";
import { AgentRuns, PlanPanel, Repairs, agentLabel, type AgentRun, type PlanView, type Repair, type TriggerInfo } from "../components/InvestigationWork";
import { Card, CardHeader, Empty, ErrorBox, Segmented, Spinner } from "../ui";

type Inv = S["InvestigationOut"];
interface EvidenceMeta { metric_name: string; sql_query_id: string; confidence: number; time_window?: { start?: string | null; end?: string | null } | null }
interface ClaimT { id: string; kind: string; text: string; section: string; evidence_ids: string[]; explanation?: string | null; source: Record<string, unknown>; evidence?: EvidenceMeta | null }
interface Report {
  title: string; question: string | null; window: { start: string; end: string; name: string };
  answer: { narrative: string; narrative_source: string; claim_ids: string[]; focus: string[] };
  sections: { id: string; title: string; claim_ids: string[] }[]; claims: ClaimT[];
  evidence_table: { claim: string; validation: string; source: Record<string, unknown>; evidence_ids: string[] }[];
  validation_status: string; validation_counts: Record<string, number>; resolution?: { method: string };
  plain?: Plain; mode?: "vessel" | "fleet" | "mixed";
  plan?: PlanView | null; agent_runs?: AgentRun[]; repairs?: Repair[];
  rejected_evidence?: { metric_name?: string | null; agent?: string | null; reason: string }[];
  origin?: "analyst" | "trigger"; trigger?: TriggerInfo | null;
}
interface PlainPoint { group: "warnings" | "clean" | "context"; tone: "alert" | "ok" | "info"; label: string | null; text: string; claim_ids: string[] }
interface PlainBlock { mmsi: number; name: string; headline: string; headline_claim_ids: string[]; points: PlainPoint[] }
interface Plain {
  vessels: PlainBlock[];
  fleet?: PlainBlock;
  fleets?: PlainBlock[];
  glossary: { term: string; meaning: string }[]; method: string;
}

function Cites({ ids }: { ids: string[] }) {
  const shown = ids.slice(0, 3);
  return (
    <span className="ml-1 inline-flex flex-wrap gap-1 align-middle">
      {shown.map((id) => <a key={id} href={`#${id}`} title="Open the verified fact behind this sentence" className="rounded-md bg-brand-100 px-1.5 py-0.5 font-mono text-[10px] text-brand-700 hover:bg-brand-200">{id}</a>)}
      {ids.length > shown.length && <span className="rounded-md bg-ink/5 px-1.5 py-0.5 font-mono text-[10px] text-ink-3">+{ids.length - shown.length}</span>}
    </span>
  );
}

const TONE = {
  alert: { icon: AlertTriangle, cls: "text-serious" },
  ok: { icon: CircleCheck, cls: "text-good" },
  info: { icon: Info, cls: "text-brand-500" },
} as const;

function PlainAnswer({ plain }: { plain: Plain }) {
  return (
    <div className="space-y-5">
      {[...(plain.fleets ?? (plain.fleet ? [plain.fleet] : [])), ...plain.vessels].map((v, bi) => {
        const isFleet = bi < (plain.fleets?.length ?? (plain.fleet ? 1 : 0));
        const groups = [
          { id: "warnings", title: "What was flagged", items: v.points.filter((p) => p.group === "warnings") },
          { id: "clean", title: "What looks normal", items: v.points.filter((p) => p.group === "clean") },
          { id: "context", title: isFleet ? "Context" : "Background", items: v.points.filter((p) => p.group === "context") },
        ].filter((g) => g.items.length);
        return (
          <div key={`${bi}-${v.mmsi}-${v.name}`}>
            <p className="text-[17px] font-medium leading-relaxed text-ink">{v.headline}</p>
            {groups.map((g) => (
              <div key={g.id} className="mt-4">
                <div className="label mb-1.5">{g.title}</div>
                <ul className="space-y-2">
                  {g.items.map((p, i) => {
                    const T = TONE[p.tone];
                    return (
                      <li key={i} className="flex gap-2.5 rounded-2xl bg-panel-2 px-3 py-2.5 text-[14px] leading-relaxed text-ink-2">
                        <T.icon size={16} className={clsx("mt-0.5 shrink-0", T.cls)} />
                        <span>{p.label && <b className="font-semibold text-ink">{p.label}. </b>}{p.text}{p.claim_ids.length > 0 && <Cites ids={p.claim_ids} />}</span>
                      </li>
                    );
                  })}
                </ul>
              </div>
            ))}
          </div>
        );
      })}
      {plain.glossary.length > 0 && (
        <div className="rounded-2xl border border-ink/5 bg-panel-2 px-4 py-3">
          <div className="label mb-1">What the terms mean</div>
          <dl className="grid gap-x-4 gap-y-1 text-[13px] sm:grid-cols-[auto_1fr]">
            {plain.glossary.map((g) => <Fragment key={g.term}><dt className="font-semibold text-ink">{g.term}</dt><dd className="text-ink-2">{g.meaning}</dd></Fragment>)}
          </dl>
        </div>
      )}
    </div>
  );
}

/** Direct answer from the local LLM answer agent, written only from the verified claims and checked. */
function AiAnswer({ inv }: { inv: Inv }) {
  const qc = useQueryClient();
  const key = ["ai-answer", inv.id];
  const q = useQuery({
    queryKey: key, staleTime: Infinity, retry: false,
    queryFn: () => api<Envelope<S["AIAnswer"]>>(`/investigations/${inv.id}/answer`, { method: "POST" }),
  });
  const again = useMutation({
    mutationFn: () => api<Envelope<S["AIAnswer"]>>(`/investigations/${inv.id}/answer`, { method: "POST", query: { refresh: true } }),
    onSuccess: (d) => qc.setQueryData(key, d),
  });
  const a = q.data?.data;
  const busy = q.isLoading || again.isPending;
  return (
    <div className="mt-4 border border-line-2 bg-panel p-5">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-ink">
          <Bot size={14} />Direct answer
          <span className="font-mono text-[10px] font-normal normal-case tracking-normal text-ink-3">answer agent{a?.model ? ` · ${a.model}` : ""}</span>
        </div>
        <div className="flex items-center gap-2">
          {a?.status === "grounded" && <span className="inline-flex items-center gap-1 text-[11px] font-semibold text-good"><ShieldCheck size={13} />Grounded · every number checked</span>}
          {a && !busy && <button className="link-btn" onClick={() => again.mutate()}><RefreshCw size={11} />Rewrite</button>}
        </div>
      </div>
      {busy && <div className="flex items-center gap-2 text-[13.5px] text-ink-3"><Loader2 size={15} className="animate-spin" />The answer agent is reading the verified facts and writing an answer…</div>}
      {!busy && q.error && <ErrorBox error={q.error} />}
      {!busy && a?.status === "grounded" && a.text && <Narrative text={a.text} />}
      {!busy && a && a.status !== "grounded" && (
        <>
          {a.fallback?.text && (
            <Narrative text={`${a.fallback.text} ${((a.fallback.cited as string[] | undefined) ?? []).map((c) => `[${c}]`).join("")}`} />
          )}
          <div className={clsx("mt-3 flex gap-2 text-[12.5px] leading-relaxed", a.status === "withheld" ? "text-warning" : "text-ink-3")}>
            <CircleSlash size={14} className="mt-0.5 shrink-0" />
            <span>
              {a.fallback?.text ? "This is the verified template answer. " : ""}
              {a.status === "withheld" ? "The language model's own wording was withheld: " : "The language model is unavailable: "}
              {a.reason}
            </span>
          </div>
        </>
      )}
      {!busy && a && <div className="mt-3 text-[11px] text-ink-3">Written by a local language model from the verified facts below only{a.ms ? ` · ${(a.ms / 1000).toFixed(1)} s` : ""}. Click a citation to see the fact.</div>}
    </div>
  );
}

function Narrative({ text }: { text: string }) {
  const parts = text.split(/(\[C\d+\])/g);
  return (
    <p className="text-[15px] leading-relaxed text-ink">
      {parts.map((p, i) => /^\[C\d+\]$/.test(p)
        ? <a key={i} href={`#${p.slice(1, -1)}`} className="mx-0.5 rounded-md bg-brand-100 px-1.5 py-0.5 font-mono text-[11px] text-brand-700 hover:bg-brand-200">{p.slice(1, -1)}</a>
        : <span key={i}>{p}</span>)}
    </p>
  );
}

interface UnansweredReport { reason: string; reading: string[]; can_answer: string[]; suggestions: string[]; question: string | null }

/** A question no grounded tool can check: say why, show how it was read, and what can be asked instead. */
function Unanswered({ inv }: { inv: Inv }) {
  const nav = useNavigate();
  const r = (inv.report ?? {}) as unknown as Partial<UnansweredReport>;
  return (
    <div className="space-y-5">
      <div className="flex items-start gap-3 border border-warning/30 bg-warning/5 p-4">
        <CircleSlash size={18} className="mt-0.5 shrink-0 text-warning" />
        <div>
          <div className="text-[15px] font-medium text-ink">This question can't be answered from AquaTrace's data</div>
          <p className="mt-1 text-[13.5px] leading-relaxed text-ink-2">{r.reason ?? inv.error}</p>
          {r.reading && r.reading.length > 0 && <p className="mt-2 text-[12.5px] text-ink-3">{r.reading.join(" ")}</p>}
        </div>
      </div>
      {inv.question && <div className="bg-panel-2 px-4 py-3 text-sm italic text-ink-2">“{inv.question}”</div>}
      {r.can_answer && (
        <div>
          <div className="label mb-2">What you can ask</div>
          <ul className="grid gap-1.5 sm:grid-cols-2">
            {r.can_answer.map((c) => <li key={c} className="flex gap-2 border border-line bg-panel-2 px-3 py-2 text-[13px] text-ink-2"><CircleCheck size={14} className="mt-0.5 shrink-0 text-good" />{c}</li>)}
          </ul>
        </div>
      )}
      {r.suggestions && (
        <div>
          <div className="label mb-2">Try one of these</div>
          <div className="flex flex-wrap gap-1.5">
            {r.suggestions.map((s) => (
              <button key={s} className="chip normal-case tracking-normal" onClick={() => nav(`/investigations?q=${encodeURIComponent(s)}`)}>{s}</button>
            ))}
          </div>
        </div>
      )}
      <p className="text-[11.5px] text-ink-3">Nothing was guessed: AquaTrace only answers with facts it can re-check in its database.</p>
    </div>
  );
}

/** The run at a glance: how much was checked, by whom, and how long it took. */
function StatStrip({ inv, r }: { inv: Inv; r: Report }) {
  const runs = r.agent_runs ?? [];
  const verified = r.validation_counts.verified ?? 0;
  const secs = inv.completed_at ? (new Date(inv.completed_at).getTime() - new Date(inv.created_at).getTime()) / 1000 : null;
  const tiles = [
    { k: "Claims verified", v: `${verified}/${r.claims.length}`, bar: r.claims.length ? verified / r.claims.length : 0 },
    { k: "Specialists", v: String(new Set(runs.map((x) => x.agent)).size || "—"), sub: [...new Set(runs.map((x) => agentLabel(x.agent)))].join(", ") },
    { k: "Tool calls", v: String(runs.reduce((a, x) => a + (x.tool_calls ?? 0), 0) || "—"), sub: `${runs.reduce((a, x) => a + (x.steps?.length ?? 0), 0)} reasoning steps` },
    { k: "Evidence items", v: String(runs.reduce((a, x) => a + x.evidence, 0) || "—"), sub: r.rejected_evidence?.length ? `${r.rejected_evidence.length} refused` : "all typed and checked" },
    { k: "Correction rounds", v: String(r.repairs?.length ?? 0), sub: r.repairs?.length ? "validator sent claims back" : "first check passed" },
    { k: "Time", v: secs != null ? `${secs.toFixed(1)} s` : "—", sub: r.plan?.source ? `plan: ${r.plan.source}` : undefined },
  ];
  return (
    <div className="stagger mt-4 grid grid-cols-2 gap-px border border-line bg-line sm:grid-cols-3 xl:grid-cols-6">
      {tiles.map((t, i) => (
        <div key={t.k} style={{ "--i": i } as React.CSSProperties} className="bg-panel px-3 py-2.5">
          <div className="label">{t.k}</div>
          <div className="num mt-1 text-[20px] text-ink">{t.v}</div>
          {t.bar != null ? (
            <div className="mt-1.5 h-1 bg-line"><div className="h-1 origin-left animate-growx bg-good" style={{ width: `${t.bar * 100}%` }} /></div>
          ) : t.sub && <div className="mt-0.5 truncate text-[10.5px] text-ink-3" title={t.sub}>{t.sub}</div>}
        </div>
      ))}
    </div>
  );
}

function ReportView({ inv }: { inv: Inv }) {
  const [pdfBusy, setPdfBusy] = useState(false);
  if (inv.status === "running") return <Spinner label="Planning the checks, gathering evidence, validating every claim…" />;
  if (inv.status === "failed") return <ErrorBox error={inv.error ?? "Investigation failed"} />;
  if (inv.status === "unanswered") return <Unanswered inv={inv} />;
  if (inv.status === "blocked" || !inv.report) {
    return (
      <div className="space-y-3">
        <div className="flex items-center gap-2 text-critical"><CircleSlash size={18} /> <b>Report withheld by the validator</b></div>
        <p className="text-sm text-ink-2">These claims did not match the database, so nothing was released:</p>
        <pre className="max-h-80 overflow-auto rounded-2xl bg-canvas p-3 font-mono text-xs">{JSON.stringify(inv.validation?.blocking ?? inv.validation, null, 2)}</pre>
      </div>
    );
  }
  const r = inv.report as unknown as Report;
  const claims = Object.fromEntries(r.claims.map((c) => [c.id, c]));
  const status = Object.fromEntries(r.evidence_table.map((e) => [e.claim, e.validation]));
  const exportPdf = async () => {
    setPdfBusy(true);
    try {
      const blob = await api<Blob>(`/investigations/${inv.id}/export`, { query: { format: "pdf" } });
      const url = URL.createObjectURL(blob);
      Object.assign(document.createElement("a"), { href: url, download: `investigation-${inv.id}.pdf` }).click();
      URL.revokeObjectURL(url);
    } finally { setPdfBusy(false); }
  };
  return (
    <div>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-xl font-semibold tracking-tight">{r.title}</h2>
          <div className="mt-1 text-xs text-ink-3">{fmt.time(r.window.start)} → {fmt.time(r.window.end)} · {r.resolution?.method}</div>
          {r.origin === "trigger" && r.trigger && (
            <div className="mt-2 inline-flex flex-wrap items-center gap-1.5 bg-brand-50 px-2.5 py-1 text-[12px] text-brand-700">
              <Zap size={13} /><b>Automatic brief</b> · started by the {r.trigger.sender_name} agent's signed trigger:
              {" "}{fmt.label(r.trigger.anomaly_type)} ({r.trigger.severity}){r.trigger.summary ? ` · ${r.trigger.summary}` : ""}
            </div>
          )}
        </div>
        <div className="flex items-center gap-2">
          <span className="inline-flex items-center gap-1.5 rounded-full bg-good/10 px-3 py-1.5 text-xs font-semibold text-good">
            <ShieldCheck size={14} />Validated · {r.validation_counts.verified ?? 0}/{r.claims.length} claims verified
          </span>
          <button className="link-btn" onClick={exportPdf} disabled={pdfBusy}><Download size={13} />{pdfBusy ? "Exporting…" : "PDF"}</button>
        </div>
      </div>
      <StatStrip inv={inv} r={r} />
      {r.question && <div className="mt-4 rounded-2xl bg-panel-2 px-4 py-3 text-sm italic text-ink-2">“{r.question}”</div>}
      <AiAnswer inv={inv} />
      <InvestigationMap mmsi={((r.resolution as { vessels?: number[] } | undefined)?.vessels ?? inv.mmsi ?? []).slice(0, 5)} />
      <div className="mt-4 rounded-3xl border border-line bg-panel-2 p-5">
        <div className="mb-3 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-brand-600"><Sparkles size={13} />Verified summary</div>
        {r.plain ? (
          <>
            <PlainAnswer plain={r.plain} />
            <details className="group mt-4 rounded-2xl border border-ink/5 bg-panel-2 px-4 py-3">
              <summary className="flex cursor-pointer list-none items-center gap-1.5 text-[13px] font-medium text-ink-2">
                <ChevronDown size={14} className="transition group-open:rotate-180" />Technical detail for analysts
              </summary>
              <div className="mt-2"><Narrative text={r.answer.narrative} /></div>
              <div className="mt-2 text-[11px] text-ink-3">{r.answer.narrative_source}</div>
            </details>
            <div className="mt-2 text-[11px] text-ink-3">{r.plain.method}</div>
          </>
        ) : (
          <>
            <Narrative text={r.answer.narrative} />
            <div className="mt-2 text-[11px] text-ink-3">{r.answer.narrative_source} · re-run this investigation for a plain-language answer</div>
          </>
        )}
      </div>
      {r.plan && <PlanPanel plan={r.plan} />}
      {r.agent_runs && r.agent_runs.length > 0 && <AgentRuns runs={r.agent_runs} />}
      {r.repairs && <Repairs repairs={r.repairs} rejected={r.rejected_evidence ?? []} />}
      {r.sections.map((s) => (
        <section key={s.id} className="mt-6">
          <h3 className="label mb-2">{s.title}{s.id === r.sections[0]?.id ? " · verified facts" : ""}</h3>
          <div className="space-y-1.5">
            {s.claim_ids.map((id) => {
              const c = claims[id];
              return (
                <div id={id} key={id} className="flex gap-3 rounded-2xl border border-ink/5 bg-panel-2 px-3 py-2 target:ring-2 target:ring-brand-400">
                  <span className="mt-0.5 font-mono text-[11px] text-ink-3">{id}</span>
                  <div className="min-w-0 flex-1">
                    <div className="text-sm">{c.text}</div>
                    {c.explanation && <div className="mt-0.5 text-xs text-ink-3">why: {c.explanation}</div>}
                    <div className="mt-0.5 text-[11px] text-ink-3">{agentLabel(String(c.source.agent))} / {String(c.source.tool)}{c.evidence_ids.length ? ` · ${c.evidence_ids.join(", ")}` : ""}</div>
                    {c.evidence && (
                      <div className="mt-0.5 flex flex-wrap gap-x-3 font-mono text-[10.5px] text-ink-3" title="Typed evidence: the validator re-runs this registered query with the logged parameters">
                        <span>metric={c.evidence.metric_name}</span><span>query={c.evidence.sql_query_id}</span>
                        <span>confidence={c.evidence.confidence.toFixed(2)}</span>
                      </div>
                    )}
                  </div>
                  <span className={clsx("flex shrink-0 items-center gap-1 text-[11px] font-semibold", status[id] === "verified" ? "text-good" : "text-critical")}>
                    <BadgeCheck size={14} />{status[id]}
                  </span>
                </div>
              );
            })}
          </div>
        </section>
      ))}
      <div className="mt-6 text-xs text-ink-3">{inv.trace.length} signed agent messages · every claim was re-queried by the independent validator before release{r.repairs?.length ? `, after ${r.repairs.length} correction round${r.repairs.length === 1 ? "" : "s"}` : ""}.</div>
    </div>
  );
}

const EXAMPLES = [
  "How busy is the North Sea?",
  "What are the riskiest tankers in the Mediterranean?",
  "Any ship-to-ship transfers this week?",
  "Port arrivals at Rotterdam in the last 6 hours",
  "Did WATCHDOG show signs of spoofing?",
];

export default function Investigations() {
  const { id } = useParams();
  const nav = useNavigate();
  const qc = useQueryClient();
  const [params, setParams] = useSearchParams();
  const [question, setQuestion] = useState(params.get("q") ?? "");
  useEffect(() => {  // a suggested question (?q=...) fills the box
    const q = params.get("q");
    if (q) { setQuestion(q); setParams({}, { replace: true }); }
  }, [params, setParams]);
  const [mmsi, setMmsi] = useState("");
  const [window, setWindow] = useState<"6h" | "24h" | "7d">("24h");
  const [origin, setOrigin] = useState<"all" | "analyst" | "trigger">("all");
  const list = useQuery({
    queryKey: ["investigations", origin], refetchInterval: 15000,  // automatic briefs arrive without a click
    queryFn: () => api<Envelope<Inv[]>>("/investigations", { query: { limit: 30, ...(origin === "all" ? {} : { origin }) } }),
  });
  const current = useQuery({
    enabled: !!id, queryKey: ["investigation", id],
    queryFn: () => api<Envelope<Inv>>(`/investigations/${id}`),
    refetchInterval: (q) => (q.state.data?.data.status === "running" ? 1500 : false),
  });
  // Accept "MMSI 477995436", "477995436, 235070805" and the like: take the digit runs, which must be 9-digit MMSIs.
  const mmsiTokens = mmsi.match(/\d+/g) ?? [];
  const badMmsi = mmsiTokens.filter((t) => t.length !== 9);
  const mmsiError = mmsi.trim() && !mmsiTokens.length ? "Enter MMSI numbers (9 digits), e.g. 477995436"
    : badMmsi.length ? `An MMSI has 9 digits: ${badMmsi.join(", ")} does not`
    : mmsiTokens.length > 5 ? "At most 5 vessels per investigation" : null;
  const create = useMutation({
    mutationFn: () => api<Envelope<Inv>>("/investigations", { method: "POST", query: { wait: true }, body: JSON.stringify({
      question: question.trim() || undefined, mmsi: mmsiTokens.length ? mmsiTokens.map(Number) : undefined, window }) }),
    onSuccess: (r) => { qc.invalidateQueries({ queryKey: ["investigations"] }); nav(`/investigations/${r.data.id}`); },
  });
  return (
    <div className="grid gap-5 lg:grid-cols-12">
      <div className="space-y-5 lg:col-span-4">
        <Card>
          <CardHeader title="New Investigation" sub="Ask about a ship, an area, a type of ship or a topic. Every fact is re-checked before release." right={<FileSearch className="text-brand-500" size={20} />} />
          <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); create.mutate(); }}>
            <textarea className="input min-h-24" placeholder="e.g. Which tankers went dark near Hormuz today?" value={question} onChange={(e) => setQuestion(e.target.value)} />
            <div className="flex flex-wrap gap-1.5">
              {EXAMPLES.map((ex) => (
                <button key={ex} type="button" className="chip normal-case tracking-normal" onClick={() => setQuestion(ex)}>{ex}</button>
              ))}
            </div>
            <input className="input" placeholder="MMSI(s), optional — comma separated" value={mmsi} onChange={(e) => setMmsi(e.target.value)}
              aria-invalid={!!mmsiError} />
            {mmsiError && <p className="text-[12px] text-warning">{mmsiError}</p>}
            <Segmented value={window} onChange={setWindow} options={[{ value: "6h", label: "6 h" }, { value: "24h", label: "24 h" }, { value: "7d", label: "7 days" }]} />
            <button className="btn-primary w-full" disabled={create.isPending || (!question.trim() && !mmsiTokens.length) || !!mmsiError}>
              {create.isPending ? <><Loader2 size={15} className="animate-spin" />Agents investigating…</> : "Run investigation"}
            </button>
            {create.error && <ErrorBox error={create.error} />}
          </form>
        </Card>
        <Card>
          <CardHeader title="History" right={<span />} />
          <div className="mb-3"><Segmented value={origin} onChange={setOrigin} options={[{ value: "all", label: "All" }, { value: "analyst", label: "Asked" }, { value: "trigger", label: "Automatic briefs" }]} /></div>
          {list.isLoading ? <Spinner /> : (list.data?.data ?? []).length === 0 ? <Empty>{origin === "trigger" ? "No automatic briefs yet. They start when a data agent signs a trigger for a severe finding." : "No investigations yet."}</Empty> : (
            <div className="space-y-1.5">
              {list.data!.data.map((i) => (
                <Link key={i.id} to={`/investigations/${i.id}`} className={clsx("block rounded-2xl px-3 py-2 text-sm hover:bg-brand-50/60", i.id === id && "bg-brand-50")}>
                  <div className="flex items-center justify-between gap-2">
                    <span className="flex min-w-0 items-center gap-1.5">
                      {i.origin === "trigger" && <Zap size={12} className="shrink-0 text-brand-500" aria-label="Automatic brief" />}
                      <span className="truncate">{i.question ?? `MMSI ${i.mmsi?.join(", ")}`}</span>
                    </span>
                    <span className={clsx("shrink-0 text-[11px] font-semibold capitalize", i.status === "validated" ? "text-good" : i.status === "running" ? "text-ink-2" : i.status === "unanswered" ? "text-warning" : "text-critical")}>{i.status}</span>
                  </div>
                  <div className="text-[11px] text-ink-3">{fmt.ago(i.created_at)} · {i.origin === "trigger" ? "automatic brief" : i.created_by}</div>
                </Link>
              ))}
            </div>
          )}
        </Card>
      </div>
      <Card className="lg:col-span-8">
        {!id ? <Empty>Run an investigation or pick one from the history.</Empty> :
          current.isLoading ? <Spinner /> : current.error ? <ErrorBox error={current.error} /> : <ReportView inv={current.data!.data} />}
      </Card>
    </div>
  );
}
