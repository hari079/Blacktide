import { useMutation, useQuery } from "@tanstack/react-query";
import { Anchor, Loader2, ScanSearch, ShieldAlert } from "lucide-react";
import { useMemo } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api, fmt, type Envelope, type S } from "../api";
import VesselMap from "../components/VesselMap";
import { useVesselFindings } from "../findings";
import { Card, CardHeader, ClassDot, Empty, ErrorBox, Insight, LevelBadge, SeverityBadge, Spinner, Stat } from "../ui";

import { axisTick, tooltipStyle } from "./Overview";

export default function VesselDetail() {
  const mmsi = Number(useParams().mmsi);
  const nav = useNavigate();
  const prof = useQuery({ queryKey: ["vessel", mmsi], queryFn: () => api<Envelope<S["VesselProfile"]>>(`/vessels/${mmsi}`) });
  const an = useQuery({ queryKey: ["analytics", mmsi], queryFn: () => api<Envelope<S["VesselAnalytics"]>>(`/vessels/${mmsi}/analytics`, { query: { window: "24h" } }) });
  const risk = useQuery({ queryKey: ["risk", mmsi], queryFn: () => api<Envelope<S["RiskResult"]>>(`/vessels/${mmsi}/risk`) });
  const track = useQuery({ queryKey: ["track", mmsi], queryFn: () => api<Envelope<S["TrackFeature"]>>(`/vessels/${mmsi}/track`) });
  const pred = useQuery({ queryKey: ["predict", mmsi], queryFn: () => api<Envelope<S["Prediction"]>>(`/vessels/${mmsi}/predict`) });
  const anomalies = useQuery({ queryKey: ["vessel-anomalies", mmsi], queryFn: () => api<Envelope<S["Anomaly"][]>>(`/vessels/${mmsi}/anomalies`) });
  const findings = useVesselFindings(mmsi);
  const similar = useQuery({ queryKey: ["similar", mmsi], queryFn: () => api<Envelope<S["SimilarResult"]>>(`/vessels/${mmsi}/similar`, { query: { k: 6 } }) });
  const investigate = useMutation({
    mutationFn: () => api<Envelope<{ id: string }>>("/investigations", { method: "POST", query: { wait: true }, body: JSON.stringify({ mmsi: [mmsi], window: "24h" }) }),
    onSuccess: (r) => nav(`/investigations/${r.data.id}`),
  });
  const p = prof.data?.data;
  const a = an.data?.data;
  const states = useMemo(() => Object.entries(a?.time_by_state_min ?? {}).map(([k, v]) => ({ state: k.replace(/_/g, " "), minutes: v })), [a]);
  const hist = useMemo(() => (a?.speed_histogram ?? []).map((b) => ({ bin: b.max_knots == null ? `${b.min_knots}+` : `${b.min_knots}–${b.max_knots}`, count: b.count })), [a]);
  if (prof.isLoading) return <Spinner label="Loading vessel" />;
  if (prof.error) return <ErrorBox error={prof.error} />;
  if (!p) return null;
  const last = p.position;

  return (
    <div className="grid gap-5 lg:grid-cols-12">
      <Card className="lg:col-span-12">
        <div className="flex flex-col gap-5 lg:flex-row lg:items-center">
          <img src={p.photo.url} alt={p.photo.is_placeholder ? "illustrative silhouette" : p.identity.name ?? ""} className="h-28 w-44 shrink-0 border border-line bg-panel-2 object-cover" />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="display text-[30px] leading-tight">{p.identity.name ?? `MMSI ${mmsi}`}</h1>
              <LevelBadge level={p.risk.level} />
              {p.information_level === "limited" && <span className="chip"><ShieldAlert size={12} />limited information</span>}
            </div>
            <div className="mt-1 text-sm text-ink-2">MMSI {mmsi}{p.identity.imo ? ` · IMO ${p.identity.imo}` : ""}{p.identity.call_sign ? ` · ${p.identity.call_sign}` : ""} · {p.identity.flag.country ?? "flag unknown"}</div>
            <div className="mt-1 flex items-center gap-1.5 text-sm text-ink-2"><ClassDot cls={p.identity.vessel_class} />{p.identity.ship_type_label ?? "type unknown"}{p.dimensions.length_m ? ` · ${p.dimensions.length_m} × ${p.dimensions.beam_m ?? "?"} m` : ""}</div>
            <div className="mt-1 text-xs text-ink-3">
              {p.photo.is_placeholder ? "Illustrative silhouette — no licensed photo." : `Photo: ${p.photo.attribution ?? "unknown"} · ${p.photo.license ?? ""}`}
            </div>
          </div>
          <div className="grid shrink-0 grid-cols-3 gap-6 border-line lg:border-l lg:pl-6">
            <Stat label="speed" value={`${fmt.num(p.kinematics?.sog_knots)} kn`} />
            <Stat label="destination" value={<span className="text-base">{p.voyage.destination ?? "—"}</span>} />
            <Stat label="last fix" value={<span className="text-base">{fmt.ago(last?.event_time)}</span>} />
          </div>
          <button className="btn-primary shrink-0 self-start lg:self-auto" onClick={() => investigate.mutate()} disabled={investigate.isPending}>
            {investigate.isPending ? <Loader2 size={15} className="animate-spin" /> : <ScanSearch size={15} />}{investigate.isPending ? "Agents working…" : "Investigate"}
          </button>
        </div>
      </Card>

      <Card className="!p-0 overflow-hidden lg:col-span-8">
        <div className="h-[420px]">
          {last ? (
            <VesselMap vessels={[{ mmsi, lat: last.lat, lon: last.lon, sog: p.kinematics?.sog_knots ?? null, cog: p.kinematics?.cog_degrees ?? null, heading: null, nav_status: null, event_time: last.event_time, received_at: null, vessel_class: p.identity.vessel_class, name: p.identity.name, suspect_jump: last.suspect_jump }]}
              center={[last.lat, last.lon]} zoom={9} selected={mmsi}
              overlay={{ track: track.data?.data.geometry ? { type: "Feature", geometry: track.data.data.geometry as GeoJSON.Geometry, properties: track.data.data.properties } : null,
                         cone: (pred.data?.data.cone as GeoJSON.Geometry | null) ?? null, prediction: pred.data?.data.available ? pred.data.data.points : [],
                         findings: findings.data ?? [] }} />
          ) : <div className="grid h-full place-items-center text-sm text-ink-3">No position received.</div>}
        </div>
        <div className="flex flex-wrap gap-4 px-6 py-3 text-xs text-ink-2">
          <span>Track: {fmt.int(track.data?.data.properties.original_points)} fixes, simplified to {fmt.int(track.data?.data.properties.returned_points)}</span>
          <span>Forecast: {pred.data?.data.available ? pred.data.data.method : pred.data?.data.reason ?? "—"}</span>
          <span>Findings on map (24 h): {findings.data?.length ?? "—"}</span>
        </div>
      </Card>

      <Card className="lg:col-span-4">
        <CardHeader title="Risk" sub="Fused rules + models, contributions itemised" />
        {risk.data?.data.available ? (
          <>
            <div className="flex items-center gap-3"><div className="num text-[40px] leading-none">{fmt.num(risk.data.data.risk_score, 2)}</div><LevelBadge level={risk.data.data.level} /></div>
            <div className="mt-4 space-y-2.5">
              {risk.data.data.contributions.map((c) => (
                <div key={c.signal}>
                  <div className="flex justify-between text-xs"><span className="capitalize text-ink-2">{c.signal.replace(/_/g, " ")}</span><span className="tabular-nums text-ink">{c.available ? fmt.num(c.contribution, 3) : "n/a"}</span></div>
                  <div className="mt-1 h-2 bg-line"><div className="h-2 rounded-full bg-brand-500" style={{ width: `${Math.min(100, (c.contribution / Math.max(0.0001, risk.data!.data.risk_score ?? 1)) * 100)}%` }} /></div>
                  {!c.available && <div className="mt-0.5 text-[11px] text-ink-3">{c.reason}</div>}
                </div>
              ))}
            </div>
          </>
        ) : <Empty>{risk.data?.data.reason ?? "Not scored yet."}</Empty>}
        <Insight>Data quality {fmt.pct(p.data_quality.score)} · {fmt.int(p.data_quality.fixes_last_24h)} fixes in 24 h.</Insight>
      </Card>

      <Card className="lg:col-span-6">
        <CardHeader title="Movement, last 24 h" sub={a?.method} />
        {an.isLoading ? <Spinner /> : a && (
          <>
            <div className="grid grid-cols-4 gap-3">
              <Stat label="distance" value={`${fmt.num(a.distance_nm)} nm`} />
              <Stat label="max speed" value={`${fmt.num(a.max_speed_knots)} kn`} />
              <Stat label="stops" value={a.stops.length} />
              <Stat label="reception gaps" value={a.ais_gaps.length} />
            </div>
            <div className="mt-5 h-44">
              <ResponsiveContainer>
                <BarChart data={hist} margin={{ left: -18, top: 8 }}>
                  <CartesianGrid vertical={false} stroke="rgb(var(--line))" />
                  <XAxis dataKey="bin" tickLine={false} axisLine={false} tick={axisTick} />
                  <YAxis tickLine={false} axisLine={false} tick={axisTick} />
                  <Tooltip contentStyle={tooltipStyle} formatter={(v: number) => [v, "reports"]} labelFormatter={(l) => `${l} kn`} />
                  <Bar dataKey="count" fill="rgb(var(--ink))" maxBarSize={28} animationDuration={900} />
                </BarChart>
              </ResponsiveContainer>
            </div>
            <div className="label mt-1 text-center">speed distribution (kn)</div>
            <div className="mt-4 flex flex-wrap gap-2">{states.map((s) => <span key={s.state} className="chip capitalize">{s.state}: {fmt.num(s.minutes, 0)} min</span>)}</div>
          </>
        )}
      </Card>

      <Card className="lg:col-span-6">
        <CardHeader title="Findings" sub="Rule and model detections with evidence" />
        {(anomalies.data?.data ?? []).length === 0 ? <Empty>No findings for this vessel.</Empty> : (
          <div className="max-h-72 space-y-2 overflow-y-auto">
            {anomalies.data!.data.map((x) => (
              <Link to={`/anomalies?id=${x.id}`} key={x.id} className="block rounded-2xl border border-ink/5 bg-panel-2 p-3 hover:border-brand-200">
                <div className="flex items-center justify-between gap-2"><span className="text-sm font-medium capitalize">{x.type.replace(/_/g, " ")}</span><SeverityBadge severity={x.severity} /></div>
                <div className="mt-1 line-clamp-2 text-xs text-ink-2">{String((x.evidence as { summary?: string }).summary ?? "")}</div>
                <div className="mt-1 text-[11px] text-ink-3">{fmt.time(x.window_start)} · {x.method} · {x.status}</div>
              </Link>
            ))}
          </div>
        )}
      </Card>

      <Card className="lg:col-span-12">
        <CardHeader title="Similar behaviour" sub="Nearest 30-minute windows within the same class cohort (HNSW)" />
        {similar.data?.data.available ? (
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {similar.data.data.neighbours.map((n, i) => (
              <div key={i} className="rounded-2xl border border-ink/5 bg-panel-2 p-3 text-sm">
                <div className="flex justify-between"><span className="font-medium">MMSI {n.mmsi}</span><span className="tabular-nums text-ink-3">d = {fmt.num(n.distance, 3)}</span></div>
                <div className="text-xs text-ink-3"><Anchor size={11} className="mr-1 inline" />{n.source} · {fmt.time(n.start)}</div>
                <div className="mt-1 text-xs text-ink-2">{n.most_similar_features.map((f) => String(f.feature)).join(", ")}</div>
              </div>
            ))}
          </div>
        ) : <Empty>{similar.data?.data.reason ?? "Similarity unavailable."}</Empty>}
      </Card>
    </div>
  );
}
