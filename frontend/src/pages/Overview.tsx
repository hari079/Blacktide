import { useMutation, useQuery } from "@tanstack/react-query";
import { ChevronRight, Loader2, ScanSearch, Sparkles, TrendingUp } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Bar, BarChart, CartesianGrid, LabelList, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, fmt, type Envelope, type Page, type S } from "../api";
import { REGIONS, useFilters } from "../Layout";
import { Card, CardHeader, CLASS_COLOR, ErrorBox, Insight, OTHER_COLOR, Segmented, SeverityBadge, Spinner, Stat } from "../ui";

const tooltipStyle = { borderRadius: 14, border: "1px solid rgba(11,11,20,.08)", boxShadow: "0 8px 30px rgba(20,16,60,.12)", fontSize: 12 };

function ActiveVessels({ s }: { s: S["FleetSummary"] }) {
  const [by, setBy] = useState<"class" | "region">("class");
  const parts = useMemo(() => {
    if (by === "region") {
      return s.coverage.map((c, i) => ({ key: c.region, label: REGIONS[c.region]?.label ?? c.region, n: c.vessels,
        color: ["#6c4ef0", "#2a78d6", "#1baf7a", "#eb6834"][i] ?? OTHER_COLOR })).slice(0, 4);
    }
    const named = (["cargo", "tanker", "passenger"] as const).map((k) => ({ key: k, label: k, n: s.class_breakdown[k] ?? 0, color: CLASS_COLOR[k] }));
    const other = Object.entries(s.class_breakdown).filter(([k]) => !(k in CLASS_COLOR)).reduce((a, [, v]) => a + v, 0);
    return [...named, { key: "other", label: "other & unknown", n: other, color: OTHER_COLOR }];
  }, [by, s]);
  const total = parts.reduce((a, p) => a + p.n, 0) || 1;
  const lead = [...parts].sort((a, b) => b.n - a.n)[0];
  return (
    <Card className="lg:col-span-5">
      <CardHeader title="Active Vessels" sub={`Distinct vessels reporting in the ${s.window} window`} />
      <div className="flex items-center gap-3">
        <div className="num text-[44px] leading-none">{fmt.int(s.active_vessels)}</div>
        <span className="flex items-center gap-1 rounded-full bg-good/10 px-2 py-1 text-xs font-semibold text-good">
          <TrendingUp size={13} />{fmt.num(s.messages_per_min, 0)} reports/min
        </span>
      </div>
      <div className="mt-5"><Segmented value={by} onChange={setBy} options={[{ value: "class", label: "By Class" }, { value: "region", label: "By Region" }]} /></div>
      <div className="mt-5 flex h-3 gap-[2px] overflow-hidden rounded-full" role="img" aria-label="share of active vessels">
        {parts.map((p) => <div key={p.key} title={`${p.label}: ${fmt.int(p.n)}`} className="h-full first:rounded-l-full last:rounded-r-full" style={{ width: `${(p.n / total) * 100}%`, background: p.color }} />)}
      </div>
      <div className="mt-4 grid grid-cols-2 gap-4 sm:grid-cols-4">
        {parts.map((p) => (
          <div key={p.key}>
            <div className="num text-[22px]">{fmt.int(p.n)}</div>
            <div className="label mt-0.5 flex items-center gap-1.5"><span className="h-2 w-2 rounded-full" style={{ background: p.color }} />{p.label}</div>
          </div>
        ))}
      </div>
      <Insight action="Open live map" to="/map">
        <b className="font-semibold text-ink">{fmt.pct(lead.n / total)}</b> of active traffic is {lead.label}; mean speed {fmt.num(s.mean_sog_knots)} kn.
      </Insight>
    </Card>
  );
}

function FeedHealth() {
  const [series, setSeries] = useState<{ t: string; v: number }[]>([]);
  const h = useQuery({
    queryKey: ["ingestion-health"], refetchInterval: 5000,
    queryFn: () => api<S["IngestionHealth"]>("/health/ingestion"),
  });
  useEffect(() => {
    const inst = h.data?.instances[0];
    if (!inst) return;
    const v = Object.values(inst.messages_per_sec_60s).reduce((a, b) => a + b, 0);
    setSeries((s) => [...s.slice(-59), { t: new Date().toLocaleTimeString("en-GB"), v: Math.round(v * 100) / 100 }]);
  }, [h.data]);
  const inst = h.data?.instances[0];
  const rate = series.at(-1)?.v ?? 0;
  return (
    <Card className="lg:col-span-4">
      <CardHeader title="Feed Health" sub="AISStream messages per second, rolling 60 s" />
      {h.isLoading ? <Spinner /> : h.error ? <ErrorBox error={h.error} /> : (
        <>
          <div className="flex items-end justify-between gap-3">
            <div className="num text-[44px] leading-none">{fmt.num(rate)}<span className="ml-1 text-base font-medium text-ink-3">msg/s</span></div>
            <div className="h-16 w-44">
              <ResponsiveContainer>
                <LineChart data={series}>
                  <Tooltip contentStyle={tooltipStyle} formatter={(v: number) => [`${v} msg/s`, "rate"]} labelFormatter={(l) => l} />
                  <Line type="monotone" dataKey="v" stroke="#6c4ef0" strokeWidth={2} dot={false} isAnimationActive={false} />
                </LineChart>
              </ResponsiveContainer>
            </div>
          </div>
          <div className="mt-5 grid grid-cols-3 gap-3">
            <Stat label="reject rate" value={fmt.pct(inst?.reject_rate, 2)} />
            <Stat label="queue depth" value={fmt.int(inst?.queue_depth)} />
            <Stat label="reconnects" value={fmt.int(inst?.reconnect_count)} />
          </div>
          <Insight>
            Status <b className="font-semibold text-ink">{h.data?.status}</b> · last message {fmt.num(inst?.last_message_age_s)} s ago · {fmt.int(h.data?.active_vessels.last_5_min)} vessels in 5 min.
          </Insight>
        </>
      )}
    </Card>
  );
}

function Recommended({ a }: { a?: S["Anomaly"] }) {
  const nav = useNavigate();
  const run = useMutation({
    mutationFn: () => api<Envelope<{ id: string }>>("/investigations", {
      method: "POST", query: { wait: true },
      body: JSON.stringify({ mmsi: [a!.mmsi], question: `Why was MMSI ${a!.mmsi} flagged for ${a!.type.replace(/_/g, " ")}?`, window: "24h" }),
    }),
    onSuccess: (r) => nav(`/investigations/${r.data.id}`),
  });
  return (
    <section className="relative overflow-hidden rounded-4xl bg-gradient-to-br from-brand-700 via-brand-500 to-[#4f46e5] p-6 text-white shadow-glow lg:col-span-3">
      <div className="pointer-events-none absolute -right-16 -top-16 h-48 w-48 rounded-full bg-sky-300/30 blur-2xl" />
      <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-white/80"><Sparkles size={14} /> Recommended investigation</div>
      {a ? (
        <>
          <h3 className="mt-3 text-xl font-semibold leading-snug">{fmt.label(a.type)} · MMSI {a.mmsi}</h3>
          <p className="mt-2 line-clamp-3 text-sm text-white/80">{String((a.evidence as { summary?: string }).summary ?? "")}</p>
          <div className="mt-4 inline-flex items-center gap-2 rounded-full bg-white/15 py-1 pl-1 pr-3 text-xs">
            <span className="rounded-full bg-white px-2 py-0.5"><SeverityBadge severity={a.severity} /></span> detected {fmt.ago(a.detected_at)}
          </div>
          <button onClick={() => run.mutate()} disabled={run.isPending}
            className="mt-5 flex w-full items-center justify-center gap-2 rounded-2xl bg-white py-3 text-sm font-semibold text-brand-700 hover:bg-brand-50 disabled:opacity-70">
            {run.isPending ? <><Loader2 size={15} className="animate-spin" /> Agents investigating…</> : <><ScanSearch size={15} /> Run grounded investigation <ChevronRight size={14} /></>}
          </button>
          {run.error && <div className="mt-2 text-xs text-white/90">{(run.error as Error).message}</div>}
        </>
      ) : <p className="mt-3 text-sm text-white/80">No high-severity findings are open.</p>}
    </section>
  );
}

function AnomalyPipeline({ s, open }: { s: S["FleetSummary"]; open: S["Anomaly"][] }) {
  const flaggedVessels = new Set(open.map((a) => a.mmsi)).size;
  const high = open.filter((a) => a.severity === "high" || a.severity === "critical").length;
  const steps = [
    { label: "Position reports", n: s.positions },
    { label: "Vessels with open findings", n: flaggedVessels },
    { label: "High-severity findings", n: high },
  ];
  const max = Math.max(steps[0].n, 1);
  return (
    <Card className="lg:col-span-5">
      <CardHeader title="Anomaly Pipeline" sub="From raw reports to findings that need an analyst" />
      <div className="grid gap-4 sm:grid-cols-[150px_1fr]">
        <div className="space-y-3">
          <div className="rounded-3xl border border-ink/5 bg-white p-4"><Stat label="vessels flagged" value={fmt.pct(flaggedVessels / Math.max(1, s.active_vessels), 1)} /></div>
          <div className="rounded-3xl border border-ink/5 bg-white p-4"><Stat label="open findings" value={fmt.int(open.length)} /></div>
        </div>
        <div className="rounded-3xl border border-ink/5 bg-white p-4">
          <div className="grid grid-cols-3 text-[10px] font-medium uppercase tracking-wider text-ink-3">{steps.map((st) => <div key={st.label}>{st.label}</div>)}</div>
          <svg viewBox="0 0 300 90" className="my-3 h-24 w-full" preserveAspectRatio="none" role="img" aria-label="funnel">
            {[0.3, 0.6, 1].map((o, i) => {
              const h = (v: number) => 8 + 72 * Math.sqrt(v / max);
              const [a, b, c] = steps.map((x) => h(x.n));
              const k = 1 - i * 0.25;
              const path = `M0 ${45 - (a * k) / 2} C 80 ${45 - (a * k) / 2}, 70 ${45 - (b * k) / 2}, 150 ${45 - (b * k) / 2} S 230 ${45 - (c * k) / 2}, 300 ${45 - (c * k) / 2} L 300 ${45 + (c * k) / 2} C 230 ${45 + (c * k) / 2}, 220 ${45 + (b * k) / 2}, 150 ${45 + (b * k) / 2} S 70 ${45 + (a * k) / 2}, 0 ${45 + (a * k) / 2} Z`;
              return <path key={i} d={path} fill="#6c4ef0" opacity={o * 0.55} />;
            })}
          </svg>
          <div className="grid grid-cols-3">{steps.map((st) => <div key={st.label} className="num text-lg">{fmt.int(st.n)}</div>)}</div>
        </div>
      </div>
      <Insight tone={high ? "critical" : "brand"} action="Open triage queue" to="/anomalies">
        <b className="font-semibold text-ink">{high}</b> high-severity findings are open; every one carries evidence fixes.
      </Insight>
    </Card>
  );
}

function TrafficByRegion({ s }: { s: S["FleetSummary"] }) {
  const data = s.coverage.filter((c) => c.region !== "outside").map((c) => ({ name: REGIONS[c.region]?.label ?? c.region, vessels: c.vessels, positions: c.positions }));
  const total = data.reduce((a, d) => a + d.vessels, 0) || 1;
  const top = data[0];
  return (
    <Card className="lg:col-span-7">
      <CardHeader title="Traffic by Region" sub="Distinct vessels received per subscribed region" />
      <div className="h-64">
        <ResponsiveContainer>
          <BarChart data={data} margin={{ top: 18, left: -12, right: 4 }}>
            <CartesianGrid vertical={false} stroke="#ecebf3" />
            <XAxis dataKey="name" tickLine={false} axisLine={false} tick={{ fill: "#8a89a0", fontSize: 11 }} />
            <YAxis tickLine={false} axisLine={false} tick={{ fill: "#8a89a0", fontSize: 11 }} />
            <Tooltip cursor={{ fill: "rgba(108,78,240,.06)" }} contentStyle={tooltipStyle}
              formatter={(v: number, k: string) => [fmt.int(v), k === "vessels" ? "vessels" : "positions"]} />
            <Bar dataKey="vessels" fill="#8f7cf5" radius={[10, 10, 4, 4]} maxBarSize={72} isAnimationActive={false}>
              <LabelList dataKey="vessels" position="top" formatter={(v: number) => fmt.int(v)} style={{ fill: "#0b0b14", fontSize: 12, fontWeight: 600 }} />
            </Bar>
          </BarChart>
        </ResponsiveContainer>
      </div>
      {top && <Insight action="Coverage notes" to="/models">
        {top.name} carries <b className="font-semibold text-ink">{fmt.pct(top.vessels / total)}</b> of observed vessels; low counts elsewhere reflect AISStream receiver coverage.
      </Insight>}
    </Card>
  );
}

export default function Overview() {
  const { window, region } = useFilters();
  const bbox = REGIONS[region]?.bbox;
  const summary = useQuery({
    queryKey: ["fleet-summary", window, bbox], refetchInterval: 30_000,
    queryFn: () => api<Envelope<S["FleetSummary"]>>("/fleet/summary", { query: { window, bbox } }),
  });
  const open = useQuery({
    queryKey: ["anomalies-open", bbox], refetchInterval: 30_000,
    queryFn: () => api<Page<S["Anomaly"]>>("/anomalies", { query: { status: "open", bbox, limit: 500 } }),
  });
  if (summary.isLoading) return <Spinner label="Loading fleet picture" />;
  if (summary.error) return <ErrorBox error={summary.error} />;
  const s = summary.data!.data;
  const openList = open.data?.data ?? [];
  const sevRank: Record<string, number> = { critical: 4, high: 3, medium: 2, low: 1, info: 0 };
  const rec = [...openList].sort((a, b) => sevRank[b.severity] - sevRank[a.severity] || b.detected_at.localeCompare(a.detected_at))[0];
  return (
    <div className="grid gap-5 lg:grid-cols-12">
      <ActiveVessels s={s} />
      <FeedHealth />
      <Recommended a={rec} />
      <AnomalyPipeline s={s} open={openList} />
      <TrafficByRegion s={s} />
    </div>
  );
}
