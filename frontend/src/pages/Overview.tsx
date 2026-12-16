import { useMutation, useQuery } from "@tanstack/react-query";
import { Activity, Boxes, ChevronRight, Cpu, Gauge, Loader2, Radar as RadarIcon, ScanSearch, Siren, TrendingUp, Workflow } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Area, AreaChart, Bar, BarChart, CartesianGrid, LabelList, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, fmt, type Envelope, type Page, type S } from "../api";
import { REGIONS, useFilters } from "../Layout";
import { BarSpark, Card, CardHeader, CLASS_COLOR, CountUp, ErrorBox, Freshness, Insight, Meter, OTHER_COLOR, Radar, Segmented, SeverityBadge, Spinner, Stat, StatusPill } from "../ui";

export const tooltipStyle = { borderRadius: 2, border: "1px solid rgb(var(--line-2))", background: "rgb(var(--panel-2))", color: "rgb(var(--ink))", boxShadow: "var(--shadow-pop)", fontSize: 12 };
export const axisTick = { fill: "rgb(var(--ink-3))", fontSize: 10.5, fontFamily: "Geist Mono, monospace" };
const GRID = "rgb(var(--line))";
const OPEN_LIMIT = 500;

interface WindowMetric { window_start: string; window_end: string; region: string; active_vessels: number | null; positions: number | null; mean_sog_knots: number | null }

/** Headline KPIs across the top of the Command page. */
function KpiStrip({ s, openCount }: { s: S["FleetSummary"]; openCount: number }) {
  const lat = useQuery({ queryKey: ["latency"], refetchInterval: 5000, refetchIntervalInBackground: true, queryFn: () => api<{ p50_ms: number | null; p95_ms: number | null; samples: number }>("/health/latency") });
  const models = useQuery({ queryKey: ["models"], refetchInterval: 60_000, queryFn: () => api<Envelope<S["ModelCardOut"][]>>("/models") });
  const serving = new Set((models.data?.data ?? []).filter((m) => m.is_promoted).map((m) => m.name)).size;
  const items = [
    { icon: <RadarIcon size={12} />, label: "Active vessels", value: <CountUp value={s.active_vessels} />, sub: `${s.window} window` },
    { icon: <TrendingUp size={12} />, label: "Reports / min", value: <CountUp value={s.messages_per_min} />, sub: `${fmt.int(s.positions)} positions` },
    { icon: <Gauge size={12} />, label: "Latency p50", value: lat.data?.p50_ms != null ? <><CountUp value={lat.data.p50_ms} /><span className="text-[15px] text-ink-3"> ms</span></> : "—", sub: `p95 ${fmt.num(lat.data?.p95_ms, 0)} ms` },
    { icon: <Siren size={12} />, label: "Open findings", value: <><CountUp value={openCount} />{openCount >= OPEN_LIMIT && "+"}</>, sub: openCount >= OPEN_LIMIT ? `showing the newest ${OPEN_LIMIT}` : "awaiting triage" },
    { icon: <Cpu size={12} />, label: "Models serving", value: <CountUp value={serving} />, sub: "passed their gates" },
    { icon: <Activity size={12} />, label: "Mean speed", value: <><CountUp value={s.mean_sog_knots ?? null} decimals={1} /><span className="text-[15px] text-ink-3"> kn</span></>, sub: "across active vessels" },
  ];
  return (
    <div className="stagger grid grid-cols-2 gap-px border border-line bg-line md:grid-cols-3 lg:col-span-12 xl:grid-cols-6">
      {items.map((k, i) => (
        <div key={k.label} className="frame bg-panel p-4 transition-colors hover:bg-panel-2" style={{ ["--i" as string]: i }}>
          <div className="label flex items-center gap-1.5">{k.icon}{k.label}</div>
          <div className="num display mt-3 text-[30px] leading-none">{k.value}</div>
          <div className="mt-2 font-mono text-[10.5px] text-ink-3">{k.sub}</div>
        </div>
      ))}
    </div>
  );
}

function ActiveVessels({ s, updatedAt }: { s: S["FleetSummary"]; updatedAt?: number }) {
  const [by, setBy] = useState<"class" | "region">("class");
  const parts = useMemo(() => {
    if (by === "region") {
      return s.coverage.map((c, i) => ({ key: c.region, label: REGIONS[c.region]?.label ?? c.region, n: c.vessels,
        color: ["rgb(var(--ink))", "#3b8ff0", "#22c48a", "#f07a45"][i] ?? OTHER_COLOR })).slice(0, 4);
    }
    const named = (["cargo", "tanker", "passenger"] as const).map((k) => ({ key: k, label: k, n: s.class_breakdown[k] ?? 0, color: CLASS_COLOR[k] }));
    const other = Object.entries(s.class_breakdown).filter(([k]) => !(k in CLASS_COLOR)).reduce((a, [, v]) => a + v, 0);
    return [...named, { key: "other", label: "other & unknown", n: other, color: OTHER_COLOR }];
  }, [by, s]);
  const total = parts.reduce((a, p) => a + p.n, 0) || 1;
  const lead = [...parts].sort((a, b) => b.n - a.n)[0];
  return (
    <Card className="lg:col-span-5">
      <CardHeader icon={<RadarIcon size={12} />} title="Active vessels" sub={`Distinct vessels reporting in the ${s.window} window`}
        right={<StatusPill tone="good" pulse>Live</StatusPill>} />
      <Freshness at={updatedAt} className="-mt-2 mb-3" />
      <div className="flex items-end gap-3">
        <CountUp value={s.active_vessels} className="num display text-[52px] leading-none" />
        <span className="mb-1.5 font-mono text-[11px] text-good">+{fmt.num(s.messages_per_min, 0)} reports/min</span>
      </div>
      <div className="mt-5"><Segmented value={by} onChange={setBy} options={[{ value: "class", label: "By class" }, { value: "region", label: "By region" }]} /></div>
      <div className="mt-5 flex h-2 gap-[2px]" role="img" aria-label="share of active vessels">
        {parts.map((p, i) => <div key={p.key} title={`${p.label}: ${fmt.int(p.n)}`} className="h-full origin-left animate-growx transition-[width] duration-700 ease-out"
          style={{ width: `${(p.n / total) * 100}%`, background: p.color, animationDelay: `${i * 90}ms` }} />)}
      </div>
      <div className="mt-5 grid grid-cols-2 gap-4 sm:grid-cols-4">
        {parts.map((p) => (
          <div key={p.key}>
            <CountUp value={p.n} className="num block text-[20px]" />
            <div className="label mt-1 flex items-center gap-1.5"><span className="h-1.5 w-1.5" style={{ background: p.color }} />{p.label}</div>
          </div>
        ))}
      </div>
      <Insight action="Open live map" to="/map">
        <b className="font-medium text-ink">{fmt.pct(lead.n / total)}</b> of active traffic is {lead.label}; mean speed {fmt.num(s.mean_sog_knots)} kn.
      </Insight>
    </Card>
  );
}

function FeedHealth() {
  const [series, setSeries] = useState<{ t: string; v: number }[]>([]);
  const h = useQuery({ queryKey: ["ingestion-health"], refetchInterval: 5000, refetchIntervalInBackground: true, queryFn: () => api<S["IngestionHealth"]>("/health/ingestion") });
  const producer = h.data?.instances.find((i) => i.instance.endsWith("-producer"));
  const writer = h.data?.instances.find((i) => !i.instance.endsWith("-producer"));
  useEffect(() => {
    if (!producer) return;
    const v = Object.values(producer.messages_per_sec_60s).reduce((a, b) => a + b, 0);
    setSeries((s) => [...s.slice(-59), { t: new Date().toLocaleTimeString("en-GB"), v: Math.round(v * 100) / 100 }]);
  }, [h.data]); // eslint-disable-line react-hooks/exhaustive-deps
  const rate = series.at(-1)?.v ?? 0;
  const ok = h.data?.status === "ok";
  return (
    <Card className="lg:col-span-4">
      <CardHeader icon={<Workflow size={12} />} title="Feed health" sub="AISStream messages per second, rolling 60 s"
        right={<StatusPill tone={ok ? "good" : "warning"} pulse>{h.data?.status ?? "…"}</StatusPill>} />
      {h.isLoading ? <Spinner /> : h.error ? <ErrorBox error={h.error} /> : (
        <>
          <div className="flex items-end justify-between gap-3">
            <div className="flex items-baseline gap-2"><CountUp value={rate} decimals={1} className="num display text-[52px] leading-none" /><span className="font-mono text-[11px] text-ink-3">MSG/S</span></div>
            <div className="h-16 w-44">
              <ResponsiveContainer>
                <LineChart data={series}>
                  <Tooltip contentStyle={tooltipStyle} formatter={(v: number) => [`${v} msg/s`, "rate"]} labelFormatter={(l) => l} />
                  <Line type="monotone" dataKey="v" stroke="rgb(var(--ink))" strokeWidth={1.5} dot={false} isAnimationActive={false} />
                </LineChart>
              </ResponsiveContainer>
            </div>
          </div>
          <div className="mt-6 grid grid-cols-3 gap-px border border-line bg-line">
            <div className="bg-panel p-3"><Stat label="reject rate" value={fmt.pct(writer?.reject_rate, 2)} /></div>
            <div className="bg-panel p-3"><Stat label="queue depth" value={fmt.int(producer?.queue_depth)} /></div>
            <div className="bg-panel p-3"><Stat label="reconnects" value={fmt.int(producer?.reconnect_count)} /></div>
          </div>
          <Insight>
            Last message {fmt.num(producer?.last_message_age_s)} s ago · {fmt.int(h.data?.active_vessels.last_5_min)} vessels in 5 min · flush {fmt.num(writer?.last_flush_ms)} ms.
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
    <section className="frame relative overflow-hidden border border-line-2 bg-panel-2 p-5 lg:col-span-3">
      <div className="pointer-events-none absolute -right-10 -top-10 opacity-60"><Radar size={170} blips={a ? [{ x: 62, y: 38 }] : []} /></div>
      <div className="relative">
        <div className="label flex items-center gap-2"><ScanSearch size={12} />Recommended investigation</div>
        {a ? (
          <>
            <h3 className="mt-4 text-[20px] font-medium leading-snug tracking-tight">{fmt.label(a.type)}<br /><span className="font-mono text-[14px] text-ink-2">MMSI {a.mmsi}</span></h3>
            <p className="mt-3 line-clamp-3 text-[13px] leading-relaxed text-ink-2">{String((a.evidence as { summary?: string }).summary ?? "")}</p>
            <div className="mt-4 flex items-center gap-2 text-[12px] text-ink-3"><SeverityBadge severity={a.severity} /> detected {fmt.ago(a.detected_at)}</div>
            <button onClick={() => run.mutate()} disabled={run.isPending} className="btn-primary mt-5 w-full !py-2.5">
              {run.isPending ? <><Loader2 size={14} className="animate-spin" /> Agents investigating…</> : <>Run grounded investigation <ChevronRight size={14} /></>}
            </button>
            {run.error && <div className="mt-2 text-xs text-critical">{(run.error as Error).message}</div>}
          </>
        ) : <p className="mt-4 text-sm text-ink-3">No high-severity findings are open.</p>}
      </div>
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
      <CardHeader icon={<Siren size={12} />} title="Anomaly pipeline" sub="From raw reports to findings that need an analyst" />
      <div className="grid gap-px border border-line bg-line sm:grid-cols-[150px_1fr]">
        <div className="grid gap-px bg-line">
          <div className="bg-panel p-4"><Stat label="vessels flagged" value={<><CountUp value={(flaggedVessels / Math.max(1, s.active_vessels)) * 100} decimals={1} />%</>} /></div>
          <div className="bg-panel p-4"><Stat label="open findings" value={<CountUp value={open.length} />} /></div>
        </div>
        <div className="bg-panel p-4">
          <div className="grid grid-cols-3 font-mono text-[9.5px] uppercase tracking-wider text-ink-3">{steps.map((st) => <div key={st.label}>{st.label}</div>)}</div>
          <svg viewBox="0 0 300 90" className="my-3 h-24 w-full" preserveAspectRatio="none" role="img" aria-label="funnel">
            {[0.35, 0.6, 1].map((o, i) => {
              const h = (v: number) => 8 + 72 * Math.sqrt(v / max);
              const [a, b, c] = steps.map((x) => h(x.n));
              const k = 1 - i * 0.25;
              const path = `M0 ${45 - (a * k) / 2} C 80 ${45 - (a * k) / 2}, 70 ${45 - (b * k) / 2}, 150 ${45 - (b * k) / 2} S 230 ${45 - (c * k) / 2}, 300 ${45 - (c * k) / 2} L 300 ${45 + (c * k) / 2} C 230 ${45 + (c * k) / 2}, 220 ${45 + (b * k) / 2}, 150 ${45 + (b * k) / 2} S 70 ${45 + (a * k) / 2}, 0 ${45 + (a * k) / 2} Z`;
              return <path key={i} d={path} fill="rgb(var(--ink))" opacity={o * 0.32} style={{ transition: "d .9s cubic-bezier(.2,.7,.2,1)" }} />;
            })}
            <line x1="150" y1="0" x2="150" y2="90" stroke="rgb(var(--line-2))" strokeDasharray="2 3" />
          </svg>
          <div className="grid grid-cols-3">{steps.map((st) => <CountUp key={st.label} value={st.n} className="num block text-lg" />)}</div>
        </div>
      </div>
      <Insight tone={high ? "critical" : "brand"} action="Open triage queue" to="/anomalies">
        <b className="font-medium text-ink">{high}</b> high-severity findings are open; every one carries evidence fixes.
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
      <CardHeader icon={<Boxes size={12} />} title="Traffic by region" sub="Distinct vessels received per subscribed region" />
      <div className="h-64">
        <ResponsiveContainer>
          <BarChart data={data} margin={{ top: 18, left: -12, right: 4 }}>
            <CartesianGrid vertical={false} stroke={GRID} />
            <XAxis dataKey="name" tickLine={false} axisLine={false} tick={axisTick} interval={0} angle={-25} textAnchor="end" height={52} />
            <YAxis tickLine={false} axisLine={false} tick={axisTick} />
            <Tooltip cursor={{ fill: "rgb(var(--ink) / .04)" }} contentStyle={tooltipStyle}
              formatter={(v: number, k: string) => [fmt.int(v), k === "vessels" ? "vessels" : "positions"]} />
            <Bar dataKey="vessels" fill="rgb(var(--ink))" maxBarSize={44} animationDuration={900}>
              <LabelList dataKey="vessels" position="top" formatter={(v: number) => fmt.int(v)} style={{ fill: "rgb(var(--ink-2))", fontSize: 10.5, fontFamily: "Geist Mono, monospace" }} />
            </Bar>
          </BarChart>
        </ResponsiveContainer>
      </div>
      {top && <Insight action="Coverage notes" to="/models">
        {top.name} carries <b className="font-medium text-ink">{fmt.pct(top.vessels / total)}</b> of observed vessels; low counts elsewhere reflect AISStream receiver coverage.
      </Insight>}
    </Card>
  );
}

/** Spark Structured Streaming output: 5-minute windows sliding every minute. */
function RollingWindows() {
  const { region } = useFilters();
  const q = useQuery({
    queryKey: ["fleet-windows", region], refetchInterval: 15_000, refetchIntervalInBackground: true,
    queryFn: () => api<Envelope<WindowMetric[]>>("/fleet/windows", { query: { minutes: 60, region: region === "all" ? undefined : region } }),
  });
  // Only completed windows: the newest ones are still filling and would understate traffic.
  const rows = (q.data?.data ?? []).filter((r) => new Date(r.window_end).getTime() <= Date.now());
  const latestEnd = rows[0]?.window_end;
  const latest = rows.filter((r) => r.window_end === latestEnd && r.region !== "outside").sort((a, b) => (b.active_vessels ?? 0) - (a.active_vessels ?? 0));
  const series = useMemo(() => {
    const byEnd = new Map<string, number>();
    for (const r of rows) if (r.region !== "outside") byEnd.set(r.window_end, (byEnd.get(r.window_end) ?? 0) + (r.active_vessels ?? 0));
    return [...byEnd.entries()].sort((a, b) => a[0].localeCompare(b[0])).map(([t, v]) => ({ t: new Date(t).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" }), v }));
  }, [rows]);
  const max = latest[0]?.active_vessels ?? 1;
  return (
    <Card className="lg:col-span-12">
      <CardHeader icon={<Workflow size={12} />} title="Rolling fleet metrics" sub="Spark Structured Streaming · completed 5-minute windows, sliding every minute · last hour"
        right={<span className="font-mono text-[11px] text-ink-3">{latestEnd ? `window ending ${new Date(latestEnd).toLocaleTimeString("en-GB")}` : ""}</span>} />
      {q.isLoading ? <Spinner /> : q.error ? <ErrorBox error={q.error} /> : rows.length === 0 ? (
        <div className="text-sm text-ink-3">No windows yet. The Spark job writes one every 30 seconds once data is flowing.</div>
      ) : (
        <div className="grid gap-6 lg:grid-cols-[1.3fr_1fr]">
          <div>
            <div className="mb-3 flex items-baseline gap-3">
              <CountUp value={series.at(-1)?.v} className="num display text-[40px] leading-none" />
              <span className="label">active vessels · latest window</span>
            </div>
            <div className="h-44">
              <ResponsiveContainer>
                <AreaChart data={series} margin={{ left: -18, right: 4, top: 6 }}>
                  <defs>
                    <linearGradient id="winFill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stopColor="rgb(var(--ink))" stopOpacity={0.25} /><stop offset="100%" stopColor="rgb(var(--ink))" stopOpacity={0} /></linearGradient>
                  </defs>
                  <CartesianGrid vertical={false} stroke={GRID} />
                  <XAxis dataKey="t" tickLine={false} axisLine={false} tick={axisTick} minTickGap={24} />
                  <YAxis tickLine={false} axisLine={false} tick={axisTick} />
                  <Tooltip contentStyle={tooltipStyle} formatter={(v: number) => [fmt.int(v), "active vessels"]} />
                  <Area type="monotone" dataKey="v" stroke="rgb(var(--ink))" strokeWidth={1.5} fill="url(#winFill)" animationDuration={900} />
                </AreaChart>
              </ResponsiveContainer>
            </div>
          </div>
          <div className="grid content-start gap-3">
            {latest.slice(0, 7).map((r, k) => (
              <Meter key={r.region} label={REGIONS[r.region]?.label ?? r.region} value={r.active_vessels ?? 0} max={max} delay={k * 70}
                right={<>{fmt.int(r.active_vessels)} <span className="text-ink-3">· {fmt.num(r.mean_sog_knots)} kn</span></>} />
            ))}
            <div className="mt-1 flex items-center gap-2 font-mono text-[10.5px] text-ink-3"><BarSpark values={series.slice(-10).map((x) => x.v)} className="!h-5" /> vessel counts are approximate (HyperLogLog)</div>
          </div>
        </div>
      )}
    </Card>
  );
}

export default function Overview() {
  const { window, region } = useFilters();
  const bbox = REGIONS[region]?.bbox;
  const summary = useQuery({
    queryKey: ["fleet-summary", window, bbox], refetchInterval: 10_000, refetchIntervalInBackground: true,
    queryFn: () => api<Envelope<S["FleetSummary"]>>("/fleet/summary", { query: { window, bbox } }),
  });
  const open = useQuery({
    queryKey: ["anomalies-open", bbox], refetchInterval: 15_000, refetchIntervalInBackground: true,
    queryFn: () => api<Page<S["Anomaly"]>>("/anomalies", { query: { status: "open", bbox, limit: OPEN_LIMIT } }),
  });
  if (summary.isLoading) return <Spinner label="Loading fleet picture" />;
  if (summary.error) return <ErrorBox error={summary.error} />;
  const s = summary.data!.data;
  const openList = open.data?.data ?? [];
  const sevRank: Record<string, number> = { critical: 4, high: 3, medium: 2, low: 1, info: 0 };
  const rec = [...openList].sort((a, b) => sevRank[b.severity] - sevRank[a.severity] || b.detected_at.localeCompare(a.detected_at))[0];
  return (
    <div className="stagger grid gap-4 lg:grid-cols-12">
      <KpiStrip s={s} openCount={openList.length} />
      <ActiveVessels s={s} updatedAt={summary.dataUpdatedAt} />
      <FeedHealth />
      <Recommended a={rec} />
      <AnomalyPipeline s={s} open={openList} />
      <TrafficByRegion s={s} />
      <RollingWindows />
    </div>
  );
}
