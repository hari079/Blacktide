// Client for WS /ws/v1/stream (protocol aquatrace.stream.v1, types in contracts/stream-types.ts).
import { useEffect, useRef, useState } from "react";
import type { components } from "@contracts/stream-types";
import { tokenStore, wsUrl } from "./api";

type SS = components["schemas"];
export type VesselUpdate = SS["VesselUpdate"];
export type Cluster = SS["Cluster"];
export interface View { bbox: [[number, number], [number, number]]; zoom: number; classes?: string[] }
export interface StreamState {
  status: "connecting" | "live" | "reconnecting" | "closed";
  mode: "vessels" | "clusters";
  vessels: Map<number, VesselUpdate>;
  clusters: Cluster[];
  seq: number;
  lastMessage: number | null;
  total: number;
  resyncs: number;
  events: { type: string; text: string; at: number }[];
}

const initial = (): StreamState => ({
  status: "connecting", mode: "vessels", vessels: new Map(), clusters: [], seq: 0, lastMessage: null, total: 0,
  resyncs: 0, events: [],
});

export function useStream(view: View | null): StreamState {
  const [state, setState] = useState<StreamState>(initial);
  const ws = useRef<WebSocket | null>(null);
  const viewRef = useRef(view);
  viewRef.current = view;
  const seqRef = useRef(0);

  const subscribe = () => {
    const v = viewRef.current;
    if (!v || ws.current?.readyState !== WebSocket.OPEN) return;
    ws.current.send(JSON.stringify({
      type: "subscribe", bbox: v.bbox, zoom: v.zoom,
      filters: { seen_within_minutes: 60, ...(v.classes?.length ? { class: v.classes } : {}) },
    }));
  };

  useEffect(() => {
    let closed = false;
    let attempt = 0;
    let timer: number | undefined;
    const connect = () => {
      const sock = new WebSocket(wsUrl());
      ws.current = sock;
      sock.onopen = () => {
        attempt = 0;
        sock.send(JSON.stringify({ type: "auth", token: tokenStore.get()?.access_token ?? "" }));
      };
      sock.onmessage = (ev) => {
        const m = JSON.parse(ev.data);
        if (m.type === "hello") { subscribe(); return; }
        if (m.type === "ping") { sock.send(JSON.stringify({ type: "pong" })); return; }
        if (m.type === "error") { console.warn("stream error", m); return; }
        if (typeof m.seq === "number") {
          if (m.type !== "snapshot" && m.seq !== seqRef.current + 1) {
            sock.send(JSON.stringify({ type: "resync" }));
            setState((s) => ({ ...s, resyncs: s.resyncs + 1 }));
            return;
          }
          seqRef.current = m.seq;
        }
        setState((s) => {
          const next: StreamState = { ...s, status: "live", seq: seqRef.current, lastMessage: Date.now() };
          if (m.type === "snapshot") {
            next.vessels = new Map(m.vessels.map((v: VesselUpdate) => [v.mmsi, v]));
            next.clusters = m.clusters;
            next.mode = m.mode;
            next.total = m.total;
          } else if (m.type === "delta") {
            const vs = new Map(s.vessels);
            for (const u of m.updates as VesselUpdate[]) vs.set(u.mmsi, u);
            for (const r of m.removed as number[]) vs.delete(r);
            next.vessels = vs;
            if (m.clusters) next.clusters = m.clusters;
            if (s.mode === "vessels") next.total = vs.size;
          } else if (m.type === "anomaly_created" || m.type === "zone_event") {
            const text = m.type === "anomaly_created"
              ? `${m.anomaly.type.replace(/_/g, " ")} · MMSI ${m.anomaly.mmsi} (${m.anomaly.severity})`
              : `${m.event.type} ${m.event.zone_name} · MMSI ${m.event.mmsi}`;
            next.events = [{ type: m.type, text, at: Date.now() }, ...s.events].slice(0, 30);
          }
          return next;
        });
      };
      sock.onclose = () => {
        if (closed) return;
        setState((s) => ({ ...s, status: "reconnecting" }));
        attempt += 1;
        timer = window.setTimeout(connect, Math.min(15000, 500 * 2 ** attempt) * (0.7 + Math.random() * 0.6));
      };
    };
    connect();
    return () => { closed = true; window.clearTimeout(timer); ws.current?.close(); setState((s) => ({ ...s, status: "closed" })); };
  }, []);

  useEffect(() => { subscribe(); }, [view?.bbox.flat().join(","), view?.zoom, view?.classes?.join(",")]);
  return state;
}
