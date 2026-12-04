import "maplibre-gl/dist/maplibre-gl.css";
import maplibregl, { type GeoJSONSource, type Map as MLMap } from "maplibre-gl";
import { useEffect, useRef, useState } from "react";
import type { Cluster, VesselUpdate } from "../useStream";
import { cssColor, getTheme, MAP_STYLES as STYLES, useTheme, type Theme } from "../theme";
import { CLASS_COLOR, OTHER_COLOR } from "../ui";
import { FindingsLegend, findingsGeo, kindColor, KINDS, type Anomaly } from "../findings";


/** Sources and overlay layers, coloured from the current theme. Re-run after every style change. */
function addLayers(m: MLMap) {
  const ink = cssColor("ink"), canvas = cssColor("canvas"), muted = cssColor("ink-2");
  for (const id of ["lanes", "track", "cone", "pred", "f-lines", "f-points", "vessels", "clusters"]) {
    if (!m.getSource(id)) m.addSource(id, { type: "geojson", data: EMPTY });
  }
  m.addLayer({ id: "lanes", type: "line", source: "lanes", paint: { "line-color": muted, "line-width": 1.5, "line-opacity": 0.45, "line-dasharray": [2, 2] } });
  m.addLayer({ id: "cone", type: "fill", source: "cone", paint: { "fill-color": ink, "fill-opacity": 0.08 } });
  // Solid where reports were close together; faint dashes where the ship went unreported (path between unknown).
  m.addLayer({ id: "track", type: "line", source: "track", filter: ["!", ["get", "gap"]], paint: { "line-color": ink, "line-width": 1.8 }, layout: { "line-cap": "round", "line-join": "round" } });
  m.addLayer({ id: "track-gap", type: "line", source: "track", filter: ["get", "gap"], paint: { "line-color": ink, "line-width": 1.4, "line-opacity": 0.4, "line-dasharray": [2, 3] } });
  m.addLayer({ id: "pred", type: "circle", source: "pred", paint: { "circle-radius": 3.5, "circle-color": canvas, "circle-stroke-color": ink, "circle-stroke-width": 1.5 } });
  // Findings: one colour per kind; dotted for jumps and silent gaps, dashed for meetings, solid for collision risk.
  const kinds = Object.keys(KINDS);
  const colorBy = ["match", ["get", "kind"], ...kinds.flatMap((k) => [k, kindColor(k)]), kindColor("other")] as unknown as string;
  for (const k of kinds) {
    if (!KINDS[k].line) continue;
    m.addLayer({ id: `f-line-${k}`, type: "line", source: "f-lines", filter: ["==", ["get", "kind"], k],
      paint: { "line-color": kindColor(k), "line-width": 2.5, ...(KINDS[k].dash ? { "line-dasharray": KINDS[k].dash } : {}) } });
  }
  m.addLayer({ id: "f-halo", type: "circle", source: "f-points", paint: { "circle-radius": 11, "circle-color": colorBy, "circle-opacity": 0.18 } });
  m.addLayer({ id: "f-points", type: "circle", source: "f-points", paint: {
    "circle-radius": 5.5, "circle-color": colorBy, "circle-stroke-color": canvas, "circle-stroke-width": 2 } });
  m.addLayer({ id: "clusters", type: "circle", source: "clusters", paint: {
    "circle-color": ink, "circle-opacity": 0.14, "circle-stroke-color": ink, "circle-stroke-width": 1,
    "circle-radius": ["interpolate", ["linear"], ["get", "count"], 1, 10, 50, 18, 500, 30],
  } });
  m.addLayer({ id: "cluster-count", type: "symbol", source: "clusters", layout: { "text-field": ["to-string", ["get", "count"]], "text-size": 11, "text-font": ["Open Sans Bold"] }, paint: { "text-color": ink } });
  m.addLayer({ id: "vessels", type: "circle", source: "vessels", paint: {
    "circle-radius": ["case", ["get", "selected"], 9, 5.5],
    "circle-color": ["match", ["get", "group"], "cargo", CLASS_COLOR.cargo, "tanker", CLASS_COLOR.tanker, "passenger", CLASS_COLOR.passenger, OTHER_COLOR],
    // 2px surface ring separates overlapping marks; a suspect jump is a status ring (legend: "suspect position").
    "circle-stroke-color": ["case", ["get", "suspect"], cssColor("critical"), canvas],
    "circle-stroke-width": ["case", ["get", "suspect"], 3, ["get", "selected"], 3, 2],
  } });
}
const EMPTY = { type: "FeatureCollection", features: [] } as GeoJSON.FeatureCollection;

/** Longer than this without a report, the drawn straight line is only a guess at the path. */
export const GAP_S = 600;

/** Split a track into runs of solid (well reported) and gap segments, using each point's ``gap_before_s``. */
export function splitTrack(track: GeoJSON.Feature | null | undefined): GeoJSON.FeatureCollection {
  if (!track?.geometry || track.geometry.type !== "LineString") return EMPTY;
  const coords = track.geometry.coordinates;
  const pts = (track.properties?.points ?? []) as { gap_before_s?: number | null }[];
  if (pts.length !== coords.length) return { type: "FeatureCollection", features: [{ ...track, properties: { gap: false } }] };
  const out: GeoJSON.Feature[] = [];
  let run: number[][] = [coords[0]], gap = false;
  for (let i = 1; i < coords.length; i++) {
    const g = (pts[i].gap_before_s ?? 0) > GAP_S;
    if (g !== gap && run.length > 1) {
      out.push({ type: "Feature", geometry: { type: "LineString", coordinates: run }, properties: { gap } });
      run = [coords[i - 1]];
    }
    gap = g;
    run.push(coords[i]);
  }
  if (run.length > 1) out.push({ type: "Feature", geometry: { type: "LineString", coordinates: run }, properties: { gap } });
  return { type: "FeatureCollection", features: out };
}

export interface Overlay {
  track?: GeoJSON.Feature | null;
  cone?: GeoJSON.Geometry | null;
  prediction?: { lat: number; lon: number; minutes_ahead: number }[];
  lanes?: GeoJSON.FeatureCollection | null;
  findings?: Anomaly[];
}

export default function VesselMap({ vessels, clusters, mode, center, zoom, onView, onSelect, selected, overlay, className, legendClass }: {
  vessels: VesselUpdate[]; clusters?: Cluster[]; mode?: string; center: [number, number]; zoom: number;
  onView?: (bbox: [[number, number], [number, number]], zoom: number) => void; onSelect?: (mmsi: number) => void;
  selected?: number | null; overlay?: Overlay; className?: string; legendClass?: string;
}) {
  const el = useRef<HTMLDivElement>(null);
  const map = useRef<MLMap | null>(null);
  const ready = useRef(false);
  // Data can arrive before the style has loaded; this counter re-runs the data effects after each (re)load.
  const [loaded, setLoaded] = useState(0);
  const theme = useTheme();
  const styleTheme = useRef<Theme>(getTheme());
  const fitted = useRef<string | null>(null);
  const cb = useRef({ onView, onSelect });
  cb.current = { onView, onSelect };

  useEffect(() => {
    const m = new maplibregl.Map({ container: el.current!, style: STYLES[styleTheme.current], center: [center[1], center[0]], zoom, attributionControl: { compact: true } });
    map.current = m;
    m.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");
    const emit = () => {
      const b = m.getBounds();
      cb.current.onView?.([[Math.max(-90, b.getSouth()), Math.max(-180, b.getWest())], [Math.min(90, b.getNorth()), Math.min(180, b.getEast())]], m.getZoom());
    };
    m.on("load", () => {
      addLayers(m);
      m.on("click", "vessels", (e) => { const f = e.features?.[0]; if (f) cb.current.onSelect?.(Number(f.properties?.mmsi)); });
      m.on("click", "clusters", (e) => { const f = e.features?.[0]; if (f) m.easeTo({ center: (f.geometry as GeoJSON.Point).coordinates as [number, number], zoom: m.getZoom() + 2 }); });
      for (const id of ["vessels", "clusters"]) {
        m.on("mouseenter", id, () => { m.getCanvas().style.cursor = "pointer"; });
        m.on("mouseleave", id, () => { m.getCanvas().style.cursor = ""; });
      }
      const popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 10 });
      m.on("mousemove", "vessels", (e) => {
        const p = e.features?.[0]?.properties;
        if (!p) return;
        popup.setLngLat(e.lngLat).setHTML(
          `<div style="font:12px Inter,sans-serif"><b>${p.name ?? "MMSI " + p.mmsi}</b><br/>${p.vessel_class ?? "unknown class"} · ${p.sog ?? "—"} kn · ${p.cog ?? "—"}°</div>`,
        ).addTo(m);
      });
      m.on("mouseleave", "vessels", () => popup.remove());
      m.on("mousemove", "f-points", (e) => {
        const p = e.features?.[0]?.properties;
        if (!p) return;
        m.getCanvas().style.cursor = "help";
        const k = KINDS[p.kind] ?? KINDS.other;
        const esc = (x: string) => x.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[c]!);
        popup.setLngLat(e.lngLat).setHTML(
          `<div style="font:12px Inter,sans-serif;max-width:260px"><b style="color:${kindColor(p.kind)}">${k.label}</b> · ${p.severity}<br/>`
          + `<span style="opacity:.8">${esc(String(p.summary ?? "")).slice(0, 220)}</span><br/><span style="opacity:.6">${new Date(p.t).toLocaleString()}</span></div>`,
        ).addTo(m);
      });
      m.on("mouseleave", "f-points", () => { m.getCanvas().style.cursor = ""; popup.remove(); });
      ready.current = true;
      setLoaded((n) => n + 1);
      emit();
    });
    m.on("moveend", emit);
    // MapLibre only re-measures on window resize. Watch the container too, so a map created before its
    // layout settled (lazy route, hidden tab, panel toggles) still renders and requests tiles.
    const observer = new ResizeObserver(() => m.resize());
    observer.observe(el.current!);
    return () => { observer.disconnect(); m.remove(); ready.current = false; setLoaded(0); fitted.current = null; };
  }, []);

  // Theme switch: swap the basemap in place (the view is kept), then re-add the overlays and their data.
  useEffect(() => {
    const m = map.current;
    if (!m || !ready.current || styleTheme.current === theme) return;
    styleTheme.current = theme;
    ready.current = false;
    m.setStyle(STYLES[theme]);
    m.once("style.load", () => { addLayers(m); ready.current = true; setLoaded((n) => n + 1); });
  }, [theme, loaded]);

  useEffect(() => { map.current?.flyTo({ center: [center[1], center[0]], zoom, duration: 900 }); }, [center[0], center[1], zoom]);

  useEffect(() => {
    const m = map.current;
    if (!m || !ready.current) return;
    (m.getSource("vessels") as GeoJSONSource).setData({
      type: "FeatureCollection",
      features: mode === "clusters" ? [] : vessels.map((v) => ({
        type: "Feature", geometry: { type: "Point", coordinates: [v.lon, v.lat] },
        properties: { ...v, group: v.vessel_class && v.vessel_class in CLASS_COLOR ? v.vessel_class : "other", suspect: v.suspect_jump, selected: v.mmsi === selected },
      })),
    });
    (m.getSource("clusters") as GeoJSONSource).setData({
      type: "FeatureCollection",
      features: mode === "clusters" ? (clusters ?? []).map((c) => ({ type: "Feature", geometry: { type: "Point", coordinates: [c.lon, c.lat] }, properties: { count: c.count } })) : [],
    });
  }, [vessels, clusters, mode, selected, loaded]);

  useEffect(() => {
    const m = map.current;
    if (!m || !ready.current) return;
    (m.getSource("track") as GeoJSONSource).setData(splitTrack(overlay?.track));
    (m.getSource("cone") as GeoJSONSource).setData(overlay?.cone ? { type: "Feature", geometry: overlay.cone, properties: {} } as GeoJSON.Feature : EMPTY);
    (m.getSource("pred") as GeoJSONSource).setData({ type: "FeatureCollection", features: (overlay?.prediction ?? []).map((p) => ({ type: "Feature", geometry: { type: "Point", coordinates: [p.lon, p.lat] }, properties: { m: p.minutes_ahead } })) });
    (m.getSource("lanes") as GeoJSONSource).setData(overlay?.lanes ?? EMPTY);
    const fg = findingsGeo(overlay?.findings ?? []);
    (m.getSource("f-lines") as GeoJSONSource).setData(fg.lines);
    (m.getSource("f-points") as GeoJSONSource).setData(fg.points);
    if (overlay?.track?.geometry && overlay.track.geometry.type === "LineString") {
      const coords = overlay.track.geometry.coordinates as [number, number][];
      // Fit once per track, not on every re-render (callers pass a fresh overlay object each render).
      const key = `${coords.length}:${coords[0]}:${coords[coords.length - 1]}`;
      if (coords.length > 1 && fitted.current !== key) {
        fitted.current = key;
        const b = coords.reduce((bb, c) => bb.extend(c), new maplibregl.LngLatBounds(coords[0], coords[0]));
        m.fitBounds(b, { padding: 80, maxZoom: 12, duration: 800 });
      }
    }
  }, [overlay, loaded]);

  return (
    <div className={`relative ${className ?? "h-full w-full"}`}>
      <div ref={el} className="h-full w-full" />
      {overlay?.findings && <FindingsLegend findings={overlay.findings} className={legendClass}
        gaps={splitTrack(overlay.track).features.some((f) => f.properties?.gap)} />}
    </div>
  );
}
