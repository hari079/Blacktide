import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Check, ChevronDown, Loader2, Sparkles, X } from "lucide-react";
import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, fmt, type Envelope, type Page, type S } from "../api";
import { useAuth } from "../auth";
import { REGIONS, useFilters } from "../Layout";
import { Card, CardHeader, Empty, ErrorBox, Segmented, SeverityBadge, Spinner } from "../ui";

const TYPES = ["all", "position_jump", "ais_gap", "collision_risk", "rendezvous", "ml_anomaly", "loitering", "identity_change"] as const;

type Explain = S["AnomalyExplanation"];

/** The explanation text with its [F3] citations as small chips that light up the fact they point to. */
function Cited({ text, onHover }: { text: string; onHover: (id: string | null) => void }) {
  return (
    <>
      {text.split(/(\[F\d+\])/).map((part, i) => {
        const m = part.match(/^\[(F\d+)\]$/);
        return m ? (
          <span key={i} onMouseEnter={() => onHover(m[1])} onMouseLeave={() => onHover(null)}
            className="mx-0.5 inline-block cursor-help border border-line bg-panel px-1 align-middle font-mono text-[10px] text-ink-3 hover:border-ink-2 hover:text-ink">{m[1]}</span>
        ) : <span key={i}>{part}</span>;
      })}
    </>
  );
}

/** Evidence for an operator: the local LLM's explanation, the facts it rests on, and the raw data last. */
export function EvidencePanel({ a }: { a: S["Anomaly"] }) {
  const q = useQuery({ queryKey: ["anomaly-explain", a.id], staleTime: Infinity, retry: false,
    queryFn: () => api<Envelope<Explain>>(`/anomalies/${a.id}/explain`) });
  const [hover, setHover] = useState<string | null>(null);
  const x = q.data?.data;
  return (
    <div className="mt-3 space-y-3">
      <div className="border border-line bg-panel p-4">
        <div className="mb-2 flex flex-wrap items-center gap-2 text-xs font-semibold uppercase tracking-wider">
          <Sparkles size={13} className="text-brand-500" />AI explanation
          {x?.model && <span className="font-mono text-[10px] font-normal normal-case tracking-normal text-ink-3">local LLM · {x.model}</span>}
          {x?.status === "grounded" && <span className="ml-auto inline-flex items-center gap-1 text-[11px] font-medium normal-case tracking-normal text-good"><Check size={12} />Grounded · every number checked</span>}
        </div>
        {q.isLoading ? (
          <div className="flex items-center gap-2 text-sm text-ink-3"><Loader2 size={14} className="animate-spin" />The local model is reading the evidence…</div>
        ) : q.error ? <ErrorBox error={q.error} /> : x?.text ? (
          <p className="text-[14.5px] leading-relaxed text-ink"><Cited text={x.text} onHover={setHover} /></p>
        ) : <p className="text-sm text-ink-3">{x?.reason}</p>}
        {x?.status === "grounded" && <p className="mt-2 text-[11px] text-ink-3">Written by the local model from the facts below only · {fmt.num((x.ms ?? 0) / 1000, 1)} s. Hover a citation to see its fact.</p>}
      </div>
      {x && (
        <div className="border border-line bg-panel p-4">
          <div className="mb-2 text-xs font-semibold uppercase tracking-wider text-ink-2">What the evidence shows</div>
          <ol className="space-y-1.5">
            {x.facts.map((f) => (
              <li key={f.id} className={clsx("flex gap-2.5 px-2 py-1 text-[13px] transition-colors",
                hover === f.id ? "bg-brand-50 text-ink" : x.cited.includes(f.id) ? "text-ink" : "text-ink-2")}>
                <span className="mt-0.5 shrink-0 font-mono text-[10.5px] text-ink-3">{f.id}</span><span>{f.text}</span>
              </li>
            ))}
          </ol>
        </div>
      )}
      <details className="group">
        <summary className="flex cursor-pointer list-none items-center gap-1.5 text-[12px] text-ink-3 hover:text-ink">
          <ChevronDown size={13} className="transition group-open:rotate-180" />Raw evidence (JSON, for analysts)
        </summary>
        <pre className="mt-2 max-h-72 overflow-auto rounded-2xl bg-canvas p-3 font-mono text-[11px] text-ink-2">{JSON.stringify(a.evidence, null, 2)}</pre>
      </details>
    </div>
  );
}

function Row({ a, canTriage }: { a: S["Anomaly"]; canTriage: boolean }) {
  const [open, setOpen] = useState(false);
  const qc = useQueryClient();
  const triage = useMutation({
    mutationFn: (status: string) => api(`/anomalies/${a.id}/status`, { method: "POST", body: JSON.stringify({ status }) }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["anomaly-feed"] }),
  });
  const ev = a.evidence as Record<string, unknown>;
  return (
    <div className="rounded-3xl border border-ink/5 bg-panel-2 p-4">
      <div className="flex flex-wrap items-center gap-3">
        <SeverityBadge severity={a.severity} />
        <span className="font-medium capitalize">{a.type.replace(/_/g, " ")}</span>
        <Link to={`/vessels/${a.mmsi}`} className="text-sm text-brand-600 hover:underline">MMSI {a.mmsi}</Link>
        <span className="text-xs text-ink-3">{fmt.time(a.window_start)} → {fmt.time(a.window_end)}</span>
        <span className={clsx("ml-auto chip", a.status !== "open" && "opacity-70")}>{a.status}</span>
      </div>
      <p className="mt-2 text-sm text-ink-2">{String(ev.summary ?? "")}</p>
      <div className="mt-2 text-xs text-ink-3">Rule: {String(ev.rule ?? a.method)}</div>
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <button onClick={() => setOpen((o) => !o)} className="link-btn"><Sparkles size={13} />{open ? "Hide explanation" : "Explain"}<ChevronDown size={13} className={clsx(open && "rotate-180")} /></button>
        {canTriage && a.status === "open" && <>
          <button className="link-btn" onClick={() => triage.mutate("acknowledged")}><Check size={13} />Acknowledge</button>
          <button className="link-btn" onClick={() => triage.mutate("confirmed")}>Confirm</button>
          <button className="link-btn text-ink-2" onClick={() => triage.mutate("dismissed")}><X size={13} />Dismiss</button>
        </>}
        {a.status_by && <span className="text-xs text-ink-3">by {a.status_by} {fmt.ago(a.status_at)}</span>}
      </div>
      {open && <EvidencePanel a={a} />}
    </div>
  );
}

export default function Anomalies() {
  const { region } = useFilters();
  const { user } = useAuth();
  const [params] = useSearchParams();
  const [type, setType] = useState<(typeof TYPES)[number]>("all");
  const [status, setStatus] = useState<"open" | "all">("open");
  const id = params.get("id");
  const feed = useQuery({
    queryKey: ["anomaly-feed", type, status, region, id], refetchInterval: 30_000,
    queryFn: async () => id
      ? { data: [(await api<Envelope<S["Anomaly"]>>(`/anomalies/${id}`)).data] } as Page<S["Anomaly"]>
      : api<Page<S["Anomaly"]>>("/anomalies", { query: { type: type === "all" ? undefined : type, status: status === "all" ? undefined : status, bbox: REGIONS[region]?.bbox, limit: 100 } }),
  });
  return (
    <Card>
      <CardHeader title="Anomaly Triage" sub="Every finding lists its rule, thresholds and evidence fixes" />
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <Segmented value={type} onChange={setType} options={TYPES.map((t) => ({ value: t, label: t === "all" ? "All types" : t.replace(/_/g, " ") }))} />
        <Segmented value={status} onChange={setStatus} options={[{ value: "open", label: "Open" }, { value: "all", label: "All" }]} />
      </div>
      {feed.isLoading ? <Spinner /> : feed.error ? <ErrorBox error={feed.error} /> :
        feed.data!.data.length === 0 ? <Empty>No findings match these filters.</Empty> : (
          <div className="space-y-3">{feed.data!.data.map((a) => <Row key={a.id} a={a} canTriage={user?.role !== "viewer"} />)}</div>
        )}
    </Card>
  );
}
