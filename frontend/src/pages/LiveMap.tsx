import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { Activity, ChevronRight, Radar, Route, Waypoints, X } from "lucide-react";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { api, fmt, type Envelope, type S } from "../api";
import VesselMap, { type Overlay } from "../components/VesselMap";
import { useVesselFindings } from "../findings";
import { REGIONS, useFilters } from "../Layout";
import { CLASS_COLOR, ClassDot, LevelBadge, OTHER_COLOR, Spinner } from "../ui";
import { useStream, type View } from "../useStream";

function Drawer({ mmsi, onClose, setOverlay }: { mmsi: number; onClose: () => void; setOverlay: (o: Overlay) => void }) {
  const prof = useQuery({ queryKey: ["vessel", mmsi], queryFn: () => api<Envelope<S["VesselProfile"]>>(`/vessels/${mmsi}`) });
  const [busy, setBusy] = useState<string | null>(null);
  const p = prof.data?.data;
  const showTrack = async () => {
    setBusy("track");
    try {
      const [t, pr] = await Promise.all([
        api<Envelope<S["TrackFeature"]>>(`/vessels/${mmsi}/track`, { query: { max_points: 1500 } }),
        api<Envelope<S["Prediction"]>>(`/vessels/${mmsi}/predict`, { query: { horizon_minutes: 60 } }),
      ]);
      setOverlay({
        track: t.data.geometry ? { type: "Feature", geometry: t.data.geometry as GeoJSON.Geometry, properties: t.data.properties } : null,
        cone: (pr.data.cone as GeoJSON.Geometry | null) ?? null,
        prediction: pr.data.available ? pr.data.points : [],
      });
    } finally { setBusy(null); }
  };
  return (
    <aside className="glass-strong absolute right-4 top-4 z-10 w-[340px] max-w-[calc(100%-2rem)] p-5">
      <button onClick={onClose} className="icon-btn absolute right-3 top-3" aria-label="Close"><X size={15} /></button>
      {!p ? <Spinner /> : (
        <>
          <div className="flex gap-3">
            <img src={p.photo.thumbnail_url ?? p.photo.url} alt="" className="h-16 w-24 rounded-2xl border border-ink/5 bg-brand-50 object-cover" />
            <div className="min-w-0">
              <div className="truncate text-[15px] font-semibold">{p.identity.name ?? `MMSI ${mmsi}`}</div>
              <div className="text-xs text-ink-3">MMSI {mmsi}{p.identity.imo ? ` · IMO ${p.identity.imo}` : ""}</div>
              <div className="mt-1 flex items-center gap-1.5 text-xs text-ink-2"><ClassDot cls={p.identity.vessel_class} />{p.identity.ship_type_label ?? "type unknown"} · {p.identity.flag.country ?? "flag unknown"}</div>
            </div>
          </div>
          {p.photo.is_placeholder && <div className="mt-1 text-[10px] text-ink-3">Illustrative image (no licensed photo)</div>}
          <div className="mt-4 grid grid-cols-3 gap-2 text-center">
            <div className="rounded-2xl bg-panel-2 p-2"><div className="num">{fmt.num(p.kinematics?.sog_knots)}</div><div className="label">kn</div></div>
            <div className="rounded-2xl bg-panel-2 p-2"><div className="num">{fmt.num(p.kinematics?.cog_degrees, 0)}°</div><div className="label">course</div></div>
            <div className="rounded-2xl bg-panel-2 p-2"><div className="num">{fmt.ago(p.position?.event_time)}</div><div className="label">last fix</div></div>
          </div>
          <div className="mt-3 flex items-center justify-between rounded-2xl bg-panel-2 px-3 py-2 text-sm">
            <span className="text-ink-2">Risk</span>
            <span className="flex items-center gap-2"><span className="num">{p.risk.risk_score == null ? "—" : fmt.num(p.risk.risk_score, 2)}</span><LevelBadge level={p.risk.level} /></span>
          </div>
          <div className="mt-2 text-xs text-ink-3">{p.kinematics?.nav_status_label ?? "nav status unknown"} · → {p.voyage.destination ?? "no destination"}</div>
          <div className="mt-4 flex gap-2">
            <button onClick={showTrack} className="btn-primary flex-1 !py-2 text-xs" disabled={!!busy}><Route size={14} />{busy ? "Loading…" : "Track + forecast"}</button>
            <Link to={`/vessels/${mmsi}`} className="link-btn">Dossier<ChevronRight size={13} /></Link>
          </div>
        </>
      )}
    </aside>
  );
}

export default function LiveMap() {
  const { region } = useFilters();
  const r = REGIONS[region] ?? REGIONS.all;
  const [view, setView] = useState<View | null>(null);
  const [classes, setClasses] = useState<string[]>([]);
  const [selected, setSelected] = useState<number | null>(null);
  const [overlay, setOverlay] = useState<Overlay>({});
  const [lanesOn, setLanesOn] = useState(false);
  const stream = useStream(view ? { ...view, classes } : null);
  const findings = useVesselFindings(selected);  // the selected ship's findings, drawn where they happened
  const lanes = useQuery({ enabled: lanesOn, queryKey: ["lanes"], queryFn: () => api<{ data: GeoJSON.FeatureCollection }>("/fleet/lanes", { query: { model: "lanes_live" } }) });
  const vessels = useMemo(() => [...stream.vessels.values()], [stream.vessels]);
  const counts = useMemo(() => {
    const c: Record<string, number> = { cargo: 0, tanker: 0, passenger: 0, other: 0 };
    const group = (k?: string | null) => (k && k in CLASS_COLOR ? k : "other");
    if (stream.mode === "clusters") {
      for (const cl of stream.clusters) for (const [k, n] of Object.entries(cl.classes)) c[group(k)] += n;
    } else {
      for (const v of vessels) c[group(v.vessel_class)] += 1;
    }
    return c;
  }, [vessels, stream.clusters, stream.mode]);
  const toggle = (c: string) => setClasses((cs) => (cs.includes(c) ? cs.filter((x) => x !== c) : [...cs, c]));

  return (
    <div className="glass relative h-[calc(100vh-170px)] min-h-[520px] overflow-hidden !p-0">
      <VesselMap vessels={vessels} clusters={stream.clusters} mode={stream.mode} center={r.center} zoom={r.zoom}
        onView={(bbox, zoom) => setView({ bbox, zoom })} onSelect={(m) => { setSelected(m); setOverlay({}); }}
        selected={selected} overlay={{ ...overlay, lanes: lanesOn ? lanes.data?.data : null, findings: selected ? findings.data ?? [] : undefined }}
        className="h-full w-full" legendClass="glass-strong absolute bottom-4 right-14 z-10 max-w-[260px] p-3 text-[11.5px]" />

      <aside className="glass-strong absolute left-4 top-4 z-10 w-[290px] max-w-[calc(100%-2rem)] p-5">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2 text-[15px] font-semibold"><Radar size={16} className="text-brand-500" /> Live picture</div>
          <span className={clsx("flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[11px] font-semibold",
            stream.status === "live" ? "bg-good/10 text-good" : "bg-warning/15 text-warning")}>
            {stream.status === "live" ? <span className="live-dot" /> : <Activity size={12} />}{stream.status}
          </span>
        </div>
        <div className="mt-4 grid grid-cols-2 gap-3">
          <div><div className="num text-2xl">{fmt.int(stream.total)}</div><div className="label">{stream.mode === "clusters" ? "vessels (clustered)" : "vessels in view"}</div></div>
          <div><div className="num text-2xl">#{stream.seq}</div><div className="label">stream seq{stream.resyncs ? ` · ${stream.resyncs} resync` : ""}</div></div>
        </div>
        <div className="mt-4 space-y-1.5">
          {(["cargo", "tanker", "passenger", "other"] as const).map((c) => (
            <button key={c} onClick={() => c !== "other" && toggle(c)} disabled={c === "other"}
              className={clsx("flex w-full items-center justify-between rounded-xl px-2 py-1 text-sm hover:bg-brand-50/60", classes.length && !classes.includes(c) && "opacity-40")}>
              <span className="flex items-center gap-2 capitalize"><span className="h-3 w-3 rounded-full ring-2 ring-canvas" style={{ background: c === "other" ? OTHER_COLOR : CLASS_COLOR[c] }} />{c === "other" ? "other & unknown" : c}</span>
              <span className="num text-ink-2">{fmt.int(counts[c])}</span>
            </button>
          ))}
          <div className="flex items-center gap-2 px-2 py-1 text-sm text-ink-2"><span className="h-3 w-3 rounded-full border-[3px] border-critical bg-panel-2" />suspect position (jump)</div>
        </div>
        <p className="mt-2 text-[11px] text-ink-3">Click a class to filter the stream. Zoom out below 7 for server-side clusters.</p>
        <button onClick={() => setLanesOn((x) => !x)} className={clsx("chip mt-3", lanesOn && "chip-active")}><Waypoints size={13} />Learned lanes (Channel)</button>
        {stream.events.length > 0 && (
          <div className="mt-4 max-h-36 space-y-1 overflow-y-auto border-t border-ink/5 pt-3">
            <div className="label mb-1">Live events</div>
            {stream.events.map((e, i) => <div key={i} className="text-xs text-ink-2">• {e.text} <span className="text-ink-3">{fmt.ago(new Date(e.at).toISOString())}</span></div>)}
          </div>
        )}
      </aside>
      {selected && <Drawer mmsi={selected} onClose={() => { setSelected(null); setOverlay({}); }} setOverlay={setOverlay} />}
    </div>
  );
}
