import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Check, ChevronDown, X } from "lucide-react";
import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, fmt, type Envelope, type Page, type S } from "../api";
import { useAuth } from "../auth";
import { REGIONS, useFilters } from "../Layout";
import { Card, CardHeader, Empty, ErrorBox, Segmented, SeverityBadge, Spinner } from "../ui";

const TYPES = ["all", "position_jump", "ais_gap", "collision_risk", "rendezvous", "ml_anomaly", "loitering", "identity_change"] as const;

function Row({ a, canTriage }: { a: S["Anomaly"]; canTriage: boolean }) {
  const [open, setOpen] = useState(false);
  const qc = useQueryClient();
  const triage = useMutation({
    mutationFn: (status: string) => api(`/anomalies/${a.id}/status`, { method: "POST", body: JSON.stringify({ status }) }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["anomaly-feed"] }),
  });
  const ev = a.evidence as Record<string, unknown>;
  return (
    <div className="rounded-3xl border border-ink/5 bg-white p-4">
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
        <button onClick={() => setOpen((o) => !o)} className="link-btn"><ChevronDown size={13} className={clsx(open && "rotate-180")} />Evidence</button>
        {canTriage && a.status === "open" && <>
          <button className="link-btn" onClick={() => triage.mutate("acknowledged")}><Check size={13} />Acknowledge</button>
          <button className="link-btn" onClick={() => triage.mutate("confirmed")}>Confirm</button>
          <button className="link-btn text-ink-2" onClick={() => triage.mutate("dismissed")}><X size={13} />Dismiss</button>
        </>}
        {a.status_by && <span className="text-xs text-ink-3">by {a.status_by} {fmt.ago(a.status_at)}</span>}
      </div>
      {open && <pre className="mt-3 max-h-72 overflow-auto rounded-2xl bg-ink/[0.03] p-3 font-mono text-[11px] text-ink-2">{JSON.stringify(ev, null, 2)}</pre>}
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
