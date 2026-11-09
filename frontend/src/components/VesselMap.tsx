import "maplibre-gl/dist/maplibre-gl.css";
import maplibregl, { type GeoJSONSource, type Map as MLMap } from "maplibre-gl";
import { useEffect, useRef, useState } from "react";
import type { Cluster, VesselUpdate } from "../useStream";
import { CLASS_COLOR, OTHER_COLOR } from "../ui";

// Dark vector basemap (CARTO Dark Matter, OSM data; attribution rendered by the style).
const STYLE = "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json";
const EMPTY = { type: "FeatureCollection", features: [] } as GeoJSON.FeatureCollection;

export interface Overlay {
  track?: GeoJSON.Feature | null;
  cone?: GeoJSON.Geometry | null;
  prediction?: { lat: number; lon: number; minutes_ahead: number }[];
  lanes?: GeoJSON.FeatureCollection | null;
}

export default function VesselMap({ vessels, clusters, mode, center, zoom, onView, onSelect, selected, overlay, className }: {
  vessels: VesselUpdate[]; clusters?: Cluster[]; mode?: string; center: [number, number]; zoom: number;
  onView?: (bbox: [[number, number], [number, number]], zoom: number) => void; onSelect?: (mmsi: number) => void;
  selected?: number | null; overlay?: Overlay; className?: string;
}) {
  const el = useRef<HTMLDivElement>(null);
  const map = useRef<MLMap | null>(null);
  const ready = useRef(false);
  // Data can arrive before the style has loaded; this state re-runs the data effects once it has.
  const [loaded, setLoaded] = useState(false);
  const fitted = useRef<string | null>(null);
  const cb = useRef({ onView, onSelect });
  cb.current = { onView, onSelect };

  useEffect(() => {
    const m = new maplibregl.Map({ container: el.current!, style: STYLE, center: [center[1], center[0]], zoom, attributionControl: { compact: true } });
    map.current = m;
    m.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");
    const emit = () => {
      const b = m.getBounds();
      cb.current.onView?.([[Math.max(-90, b.getSouth()), Math.max(-180, b.getWest())], [Math.min(90, b.getNorth()), Math.min(180, b.getEast())]], m.getZoom());
    };
    m.on("load", () => {
      for (const id of ["lanes", "track", "cone", "pred", "vessels", "clusters"]) m.addSource(id, { type: "geojson", data: EMPTY });
      m.addLayer({ id: "lanes", type: "line", source: "lanes", paint: { "line-color": "#a1a1aa", "line-width": 1.5, "line-opacity": 0.45, "line-dasharray": [2, 2] } });
      m.addLayer({ id: "cone", type: "fill", source: "cone", paint: { "fill-color": "#ededef", "fill-opacity": 0.08 } });
      m.addLayer({ id: "track", type: "line", source: "track", paint: { "line-color": "#ededef", "line-width": 1.8 }, layout: { "line-cap": "round", "line-join": "round" } });
      m.addLayer({ id: "pred", type: "circle", source: "pred", paint: { "circle-radius": 3.5, "circle-color": "#08080a", "circle-stroke-color": "#ededef", "circle-stroke-width": 1.5 } });
      m.addLayer({ id: "clusters", type: "circle", source: "clusters", paint: {
        "circle-color": "#ededef", "circle-opacity": 0.14, "circle-stroke-color": "#ededef", "circle-stroke-width": 1,
        "circle-radius": ["interpolate", ["linear"], ["get", "count"], 1, 10, 50, 18, 500, 30],
      } });
      m.addLayer({ id: "cluster-count", type: "symbol", source: "clusters", layout: { "text-field": ["to-string", ["get", "count"]], "text-size": 11, "text-font": ["Open Sans Bold"] }, paint: { "text-color": "#fff" } });
      m.addLayer({ id: "vessels", type: "circle", source: "vessels", paint: {
        "circle-radius": ["case", ["get", "selected"], 9, 5.5],
        "circle-color": ["match", ["get", "group"], "cargo", CLASS_COLOR.cargo, "tanker", CLASS_COLOR.tanker, "passenger", CLASS_COLOR.passenger, OTHER_COLOR],
        // 2px surface ring separates overlapping marks; a suspect jump is a status ring (legend: "suspect position").
        "circle-stroke-color": ["case", ["get", "suspect"], "#ef4444", "#08080a"],
        "circle-stroke-width": ["case", ["get", "suspect"], 3, ["get", "selected"], 3, 2],
      } });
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
      ready.current = true;
      setLoaded(true);
      emit();
    });
    m.on("moveend", emit);
    // MapLibre only re-measures on window resize. Watch the container too, so a map created before its
    // layout settled (lazy route, hidden tab, panel toggles) still renders and requests tiles.
    const observer = new ResizeObserver(() => m.resize());
    observer.observe(el.current!);
    return () => { observer.disconnect(); m.remove(); ready.current = false; setLoaded(false); fitted.current = null; };
  }, []);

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
    (m.getSource("track") as GeoJSONSource).setData(overlay?.track ? { type: "FeatureCollection", features: [overlay.track] } : EMPTY);
    (m.getSource("cone") as GeoJSONSource).setData(overlay?.cone ? { type: "Feature", geometry: overlay.cone, properties: {} } as GeoJSON.Feature : EMPTY);
    (m.getSource("pred") as GeoJSONSource).setData({ type: "FeatureCollection", features: (overlay?.prediction ?? []).map((p) => ({ type: "Feature", geometry: { type: "Point", coordinates: [p.lon, p.lat] }, properties: { m: p.minutes_ahead } })) });
    (m.getSource("lanes") as GeoJSONSource).setData(overlay?.lanes ?? EMPTY);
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

  return <div ref={el} className={className ?? "h-full w-full"} />;
}
