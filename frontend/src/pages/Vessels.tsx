import { useInfiniteQuery } from "@tanstack/react-query";
import { AlertTriangle, ChevronRight, Search } from "lucide-react";
import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, fmt, type Page, type S } from "../api";
import { REGIONS, useFilters } from "../Layout";
import { Card, CardHeader, ClassDot, ErrorBox, Segmented, Spinner } from "../ui";

const CLASSES = ["all", "cargo", "tanker", "passenger", "fishing", "tug", "pleasure", "military", "other"] as const;

export default function Vessels() {
  const [params, setParams] = useSearchParams();
  const { region } = useFilters();
  const [q, setQ] = useState(params.get("q") ?? "");
  const [cls, setCls] = useState<(typeof CLASSES)[number]>("all");
  const [sort, setSort] = useState<"-last_seen" | "-sog" | "name">("-last_seen");
  const query = params.get("q") ?? "";
  const list = useInfiniteQuery({
    queryKey: ["vessels", query, cls, sort, region],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) => api<Page<S["VesselSummary"]>>("/vessels", {
      query: { q: query || undefined, class: cls === "all" ? undefined : cls, sort, limit: 100, cursor: pageParam,
               bbox: REGIONS[region]?.bbox, seen_within_minutes: 1440 },
    }),
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
  const rows = list.data?.pages.flatMap((p) => p.data) ?? [];
  return (
    <Card>
      <CardHeader title="Vessel Register" sub="Latest position per vessel, last 24 h" right={
        <form onSubmit={(e) => { e.preventDefault(); setParams(q ? { q } : {}); }} className="flex items-center gap-2 border border-line bg-panel-2 px-3 py-1.5 transition-colors focus-within:border-ink/60">
          <Search size={15} className="text-ink-3" />
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Name, MMSI or IMO" className="w-52 bg-transparent text-sm outline-none" />
        </form>} />
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <Segmented value={cls} onChange={setCls} options={CLASSES.map((c) => ({ value: c, label: c === "all" ? "All classes" : c }))} />
        <Segmented value={sort} onChange={setSort} options={[{ value: "-last_seen", label: "Latest" }, { value: "-sog", label: "Fastest" }, { value: "name", label: "Name" }]} />
      </div>
      {list.isLoading ? <Spinner /> : list.error ? <ErrorBox error={list.error} /> : (
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead><tr className="label text-left"><th className="py-2 pl-2">Vessel</th><th>Class</th><th>Flag</th><th className="pr-4 text-right">SOG</th><th className="pr-6 text-right">COG</th><th>Status</th><th>Region</th><th className="text-right">Last fix</th><th /></tr></thead>
            <tbody>
              {rows.map((v) => (
                <tr key={v.mmsi} className="table-row">
                  <td className="py-2.5 pl-2">
                    <Link to={`/vessels/${v.mmsi}`} className="font-medium text-ink underline-offset-4 hover:underline">{v.name ?? "—"}</Link>
                    <div className="text-xs text-ink-3">MMSI {v.mmsi}{v.imo ? ` · IMO ${v.imo}` : ""}</div>
                  </td>
                  <td><span className="flex items-center gap-1.5 capitalize"><ClassDot cls={v.vessel_class} />{v.vessel_class ?? "unknown"}</span></td>
                  <td>{v.flag_iso2 ?? "—"}</td>
                  <td className="pr-4 text-right tabular-nums">{fmt.num(v.sog_knots)}</td>
                  <td className="pr-6 text-right tabular-nums">{fmt.num(v.cog_degrees, 0)}</td>
                  <td className="text-ink-2">{v.nav_status_label ?? "—"}</td>
                  <td className="text-ink-2">{REGIONS[v.region ?? ""]?.label ?? v.region ?? "—"}</td>
                  <td className="text-right text-ink-2">{fmt.ago(v.event_time)}</td>
                  <td className="pr-2 text-right">{v.has_open_anomaly && <AlertTriangle size={15} className="inline text-critical" aria-label="open anomaly" />}<ChevronRight size={15} className="inline text-ink-3" /></td>
                </tr>
              ))}
            </tbody>
          </table>
          {rows.length === 0 && <div className="py-8 text-center text-sm text-ink-3">No vessels match.</div>}
          {list.hasNextPage && <div className="mt-4 text-center"><button className="link-btn" onClick={() => list.fetchNextPage()} disabled={list.isFetchingNextPage}>{list.isFetchingNextPage ? "Loading…" : "Load more"}</button></div>}
        </div>
      )}
    </Card>
  );
}
