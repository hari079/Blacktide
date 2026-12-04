import { useQuery } from "@tanstack/react-query";
import { api, type Envelope, type S } from "./api";

/* Findings (anomalies) drawn on a map: one colour and line style per kind of finding, shared by every map
   and its legend. Geometry comes from each finding's own evidence (jump from→to, the gap's last and
   resumed fix, the other ship's fix for a collision risk or a meeting). */

export type Anomaly = S["Anomaly"];
type Pt = [number, number];

export interface FindingKind { label: string; color: string; dash?: number[]; line: string }
const PURPLE = "139 92 246";
export const KINDS: Record<string, FindingKind> = {
  collision_risk: { label: "Collision risk", color: "critical", line: "line to the other ship" },
  position_jump: { label: "Position jump", color: "serious", dash: [1, 1.6], line: "dotted: reported jump" },
  ais_gap: { label: "AIS gap (silent)", color: "warning", dash: [1, 1.6], line: "dotted: silent stretch" },
  rendezvous: { label: "Meeting at sea", color: "s1", dash: [3, 1.6], line: "dashed: the other ship" },
  loitering: { label: "Loitering", color: "s3", line: "" },
  speed: { label: "Speed anomaly", color: PURPLE, line: "" },
  other: { label: "Other finding", color: "ink-2", line: "" },
};
const SPEED = new Set(["speed_implausible", "sudden_speed_change", "speed_unusual_for_class"]);
export const kindOf = (type: string) => (type in KINDS ? type : SPEED.has(type) ? "speed" : "other");

/** A palette entry as rgb(), for map paint. Accepts a CSS variable name or a literal "r g b" triplet. */
export function kindColor(k: string): string {
  const c = KINDS[k]?.color ?? "ink-2";
  if (/^\d/.test(c)) return `rgb(${c.split(" ").join(",")})`;
  const v = getComputedStyle(document.documentElement).getPropertyValue(`--${c}`).trim().split(/\s+/).join(",");
  return `rgb(${v})`;
}

function pt(o: unknown): Pt | null {
  if (!o || typeof o !== "object") return null;
  const r = o as { lat?: unknown; lon?: unknown };
  const lat = Number(r.lat), lon = Number(r.lon);
  return Number.isFinite(lat) && Number.isFinite(lon) && r.lat != null && r.lon != null ? [lon, lat] : null;
}

/** Line and point features for a set of findings. */
export function findingsGeo(list: Anomaly[]): { lines: GeoJSON.FeatureCollection; points: GeoJSON.FeatureCollection } {
  const lines: GeoJSON.Feature[] = [], points: GeoJSON.Feature[] = [];
  for (const a of list) {
    const ev = (a.evidence ?? {}) as Record<string, unknown>;
    const k = kindOf(a.type);
    let line: Pt[] | null = null, at: Pt | null = null;
    if (a.type === "position_jump" || a.type === "course_reversal" || a.type === "sudden_speed_change") {
      const f = pt(ev.from), t = pt(ev.to);
      if (f && t) line = [f, t];
      at = t ?? f;
    } else if (a.type === "ais_gap") {
      const f = pt(ev.last_known), t = pt(ev.resumed);
      if (f && t) line = [f, t];
      at = f;
    } else if (a.type === "collision_risk") {
      const f = pt(ev.this_fix), t = pt(ev.other_fix);
      if (f && t) line = [f, t];
      at = f;
    } else if (a.type === "rendezvous") {
      const e = (ev.evidence ?? {}) as Record<string, unknown>;
      const f = pt(e.a), t = pt(e.b);
      if (f && t) line = [f, t];
      at = f;
    } else if (a.type === "loitering") {
      at = pt(ev.center);
    } else {
      at = pt(ev.peak) ?? pt(ev.last) ?? pt(ev.to) ?? pt(ev.last_fix);
    }
    at = at ?? (a.lat != null && a.lon != null ? [a.lon, a.lat] : null);
    const props = { id: a.id, kind: k, type: a.type, severity: a.severity, summary: String(ev.summary ?? ""), t: a.detected_at };
    if (line) lines.push({ type: "Feature", geometry: { type: "LineString", coordinates: line }, properties: props });
    if (at) points.push({ type: "Feature", geometry: { type: "Point", coordinates: at }, properties: props });
  }
  return { lines: { type: "FeatureCollection", features: lines }, points: { type: "FeatureCollection", features: points } };
}

/** One vessel's findings, most recent first, limited to the last `hours`. */
export function useVesselFindings(mmsi: number | null | undefined, hours = 24) {
  return useQuery({
    enabled: !!mmsi, queryKey: ["vessel-anomalies", mmsi],
    queryFn: () => api<Envelope<Anomaly[]>>(`/vessels/${mmsi}/anomalies`),
    select: (r) => {
      const since = Date.now() - hours * 3600_000;
      return r.data.filter((a) => new Date(a.window_end).getTime() >= since);
    },
  });
}

/** Legend for the kinds present on the map (nothing when there are none). */
export function FindingsLegend({ findings, className, gaps }: { findings: Anomaly[]; className?: string; gaps?: boolean }) {
  const counts = new Map<string, number>();
  for (const a of findings) counts.set(kindOf(a.type), (counts.get(kindOf(a.type)) ?? 0) + 1);
  const kinds = Object.keys(KINDS).filter((k) => counts.has(k));
  if (!kinds.length && !gaps) return null;
  return (
    <div className={className ?? "glass-strong absolute bottom-3 left-3 z-10 max-w-[260px] p-3 text-[11.5px]"}>
      <div className="label mb-1.5">{kinds.length ? "Findings on this map" : "Track"}</div>
      <div className="space-y-1">
        {kinds.map((k) => {
          const c = kindColor(k), d = KINDS[k].dash;
          return (
            <div key={k} className="flex items-center gap-2">
              <svg width="26" height="10" aria-hidden className="shrink-0">
                {KINDS[k].line && <line x1="1" y1="5" x2="19" y2="5" stroke={c} strokeWidth="2.5"
                  strokeDasharray={d ? d.map((x) => x * 2.5).join(" ") : undefined} />}
                <circle cx={KINDS[k].line ? 21 : 13} cy="5" r="4" fill={c} stroke="rgb(var(--canvas))" strokeWidth="1.5" />
              </svg>
              <span className="text-ink">{KINDS[k].label}</span>
              <span className="ml-auto tabular-nums text-ink-3">{counts.get(k)}</span>
            </div>
          );
        })}
        {gaps && (
          <div className="flex items-center gap-2">
            <svg width="26" height="10" aria-hidden className="shrink-0">
              <line x1="1" y1="5" x2="25" y2="5" stroke="rgb(var(--ink))" strokeOpacity="0.45" strokeWidth="1.6" strokeDasharray="4 5" />
            </svg>
            <span className="text-ink">No reports &gt; 10 min</span>
            <span className="ml-auto text-ink-3">path unknown</span>
          </div>
        )}
      </div>
      <div className="mt-1.5 text-[10.5px] text-ink-3">Hover a mark for its evidence · last 24 h</div>
    </div>
  );
}
