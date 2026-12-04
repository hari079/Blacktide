import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { MapPinned } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import { api, fmt, type Envelope, type S } from "../api";
import { useVesselFindings } from "../findings";
import VesselMap from "./VesselMap";

/** The vessel's own map (as on its Vessels page): track, forecast and its findings drawn where they happened. */
function ShipMap({ mmsi }: { mmsi: number }) {
  const prof = useQuery({ queryKey: ["vessel", mmsi], queryFn: () => api<Envelope<S["VesselProfile"]>>(`/vessels/${mmsi}`) });
  const track = useQuery({ queryKey: ["track", mmsi], queryFn: () => api<Envelope<S["TrackFeature"]>>(`/vessels/${mmsi}/track`) });
  const pred = useQuery({ queryKey: ["predict", mmsi], queryFn: () => api<Envelope<S["Prediction"]>>(`/vessels/${mmsi}/predict`) });
  const findings = useVesselFindings(mmsi);
  const p = prof.data?.data;
  const last = p?.position;
  if (prof.isLoading) return <div className="h-[420px] animate-pulse bg-panel-2" />;
  if (!p || !last) return <div className="grid h-[200px] place-items-center text-sm text-ink-3">No position received for this vessel.</div>;
  return (
    <>
      <div className="h-[420px]">
        <VesselMap
          vessels={[{ mmsi, lat: last.lat, lon: last.lon, sog: p.kinematics?.sog_knots ?? null, cog: p.kinematics?.cog_degrees ?? null, heading: null,
            nav_status: null, event_time: last.event_time, received_at: null, vessel_class: p.identity.vessel_class, name: p.identity.name, suspect_jump: last.suspect_jump }]}
          center={[last.lat, last.lon]} zoom={9} selected={mmsi}
          overlay={{
            track: track.data?.data.geometry ? { type: "Feature", geometry: track.data.data.geometry as GeoJSON.Geometry, properties: track.data.data.properties } : null,
            cone: (pred.data?.data.cone as GeoJSON.Geometry | null) ?? null,
            prediction: pred.data?.data.available ? pred.data.data.points : [],
            findings: findings.data ?? [],
          }} />
      </div>
      <div className="flex flex-wrap gap-4 px-4 py-2.5 text-xs text-ink-2">
        <span>Track: {fmt.int(track.data?.data.properties.original_points)} fixes, simplified to {fmt.int(track.data?.data.properties.returned_points)}</span>
        <span>Forecast: {pred.data?.data.available ? pred.data.data.method : pred.data?.data.reason ?? "—"}</span>
        <span>Findings in 24 h: {findings.data?.length ?? "—"}</span>
        <Link to={`/vessels/${mmsi}`} className="ml-auto underline hover:text-ink">Open vessel page</Link>
      </div>
    </>
  );
}

/** Map for investigations about named vessels; fleet-wide questions have no single ship to show. */
export default function InvestigationMap({ mmsi }: { mmsi: number[] }) {
  const [i, setI] = useState(0);
  if (!mmsi.length) return null;
  const cur = mmsi[Math.min(i, mmsi.length - 1)];
  return (
    <section className="mt-4 overflow-hidden border border-line bg-panel">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-2.5">
        <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider"><MapPinned size={13} />Vessel map</div>
        {mmsi.length > 1 && (
          <div className="flex gap-1">
            {mmsi.map((m, k) => (
              <button key={m} onClick={() => setI(k)} className={clsx("chip", k === i && "chip-active")}>MMSI {m}</button>
            ))}
          </div>
        )}
      </div>
      <ShipMap key={cur} mmsi={cur} />
    </section>
  );
}
