import clsx from "clsx";
import { useQuery } from "@tanstack/react-query";
import { Bell, CalendarRange, LogOut, MapPin, Search } from "lucide-react";
import { createContext, useContext, useState, type ReactNode } from "react";
import { Link, NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { api, fmt, type Page, type S } from "./api";
import { useAuth } from "./auth";
import { ThemeToggle } from "./theme";
import { Logo } from "./ui";

const TABS = [
  { to: "/", label: "Command" }, { to: "/map", label: "Live Map" }, { to: "/vessels", label: "Vessels" },
  { to: "/anomalies", label: "Anomalies" }, { to: "/investigations", label: "Investigations" }, { to: "/agents", label: "Agents" }, { to: "/models", label: "Models" },
];

export type Window = "1h" | "6h" | "24h";
interface Filters { window: Window; setWindow: (w: Window) => void; region: string; setRegion: (r: string) => void }
const FiltersCtx = createContext<Filters>({ window: "1h", setWindow: () => {}, region: "all", setRegion: () => {} });
export const useFilters = () => useContext(FiltersCtx);

// bbox strings (min_lat,min_lon,max_lat,max_lon) for the AISStream regions in config/regions.yaml.
export const REGIONS: Record<string, { label: string; bbox?: string; center: [number, number]; zoom: number }> = {
  all: { label: "All regions", center: [25, 10], zoom: 1.6 },
  english_channel: { label: "English Channel", bbox: "48.5,-6.0,51.6,2.6", center: [50.3, -1.5], zoom: 6.3 },
  danish_straits: { label: "Danish Straits", bbox: "53.5,7.5,59.0,16.0", center: [56.2, 11.6], zoom: 5.6 },
  north_sea: { label: "North Sea", bbox: "51.6,-5.0,62.0,7.5", center: [56.5, 2.5], zoom: 4.8 },
  baltic_sea: { label: "Baltic Sea", bbox: "53.5,16.0,66.0,31.0", center: [59.5, 21.5], zoom: 4.5 },
  mediterranean: { label: "Mediterranean", bbox: "30.0,-10.0,46.0,36.5", center: [38.0, 14.0], zoom: 3.6 },
  suez_red_sea: { label: "Suez / Red Sea", bbox: "12.0,32.0,31.5,44.0", center: [21, 38], zoom: 4.5 },
  hormuz: { label: "Strait of Hormuz", bbox: "22.0,54.0,27.5,60.5", center: [25.5, 57], zoom: 6 },
  india_west_coast: { label: "India west coast", bbox: "8.0,66.0,23.5,77.5", center: [16, 72], zoom: 5 },
  singapore_malacca: { label: "Singapore / Malacca", bbox: "-1.5,95.0,7.0,105.0", center: [2.5, 101], zoom: 5.5 },
  south_china_sea: { label: "South China Sea", bbox: "7.0,105.0,26.0,125.0", center: [16.5, 115], zoom: 4.2 },
  japan_korea: { label: "Japan / Korea", bbox: "30.0,125.0,46.0,146.0", center: [37.5, 135], zoom: 4.3 },
  australia_east: { label: "Eastern Australia", bbox: "-40.0,148.0,-20.0,156.0", center: [-30, 152], zoom: 4.6 },
  us_east_coast: { label: "US east coast", bbox: "31.0,-82.0,46.0,-60.0", center: [38.5, -71], zoom: 4.3 },
  us_gulf: { label: "Gulf of Mexico", bbox: "18.0,-98.0,31.0,-80.0", center: [25, -89], zoom: 4.6 },
  us_west_coast: { label: "US west coast", bbox: "30.0,-130.0,50.0,-116.0", center: [40, -123], zoom: 4.3 },
};

function FilterSelect({ icon, label, value, options, onChange }: {
  icon: ReactNode; label: string; value: string; options: { value: string; label: string }[]; onChange: (v: string) => void;
}) {
  return (
    <label className="flex cursor-pointer items-center gap-2 border border-line bg-panel px-3 py-1.5 text-[12.5px] transition-colors hover:border-line-2">
      <span className="text-ink-3">{icon}</span>
      <span className="label">{label}</span>
      <select value={value} onChange={(e) => onChange(e.target.value)}
        className="cursor-pointer appearance-none bg-transparent pr-1 font-medium text-ink outline-none [&>option]:bg-panel-2">
        {options.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
    </label>
  );
}

function StatusStrip() {
  const h = useQuery({ queryKey: ["ingestion-health"], refetchInterval: 5000, refetchIntervalInBackground: true, queryFn: () => api<S["IngestionHealth"]>("/health/ingestion") });
  const lat = useQuery({ queryKey: ["latency"], refetchInterval: 5000, refetchIntervalInBackground: true, queryFn: () => api<{ p50_ms: number | null; p95_ms: number | null }>("/health/latency") });
  const producer = h.data?.instances.find((i) => i.instance.endsWith("-producer"));
  const rate = producer ? Object.values(producer.messages_per_sec_60s).reduce((a, b) => a + b, 0) : null;
  const ok = h.data?.status === "ok";
  return (
    <div className="flex flex-wrap items-center gap-x-5 gap-y-1 font-mono text-[10.5px] uppercase tracking-[0.12em] text-ink-3">
      <span className="flex items-center gap-1.5">{ok ? <span className="live-dot" /> : <span className="h-1.5 w-1.5 rounded-full bg-warning" />}
        <span className={ok ? "text-good" : "text-warning"}>{h.data?.status ?? "connecting"}</span></span>
      <span>{fmt.num(rate)} msg/s</span>
      <span>{fmt.int(h.data?.active_vessels.last_5_min)} vessels · 5 min</span>
      <span>p50 {fmt.num(lat.data?.p50_ms, 0)} ms</span>
    </div>
  );
}

export default function Layout() {
  const { user, logout } = useAuth();
  const nav = useNavigate();
  const loc = useLocation();
  const [window, setWindow] = useState<Window>("1h");
  const [region, setRegion] = useState("all");
  const [q, setQ] = useState("");
  const open = useQuery({
    queryKey: ["anomalies-open-count"], refetchInterval: 30_000,
    queryFn: () => api<Page<S["Anomaly"]>>("/anomalies", { query: { status: "open", severity: ["high", "critical"], limit: 50 } }),
  });
  const urgent = open.data?.data.length ?? 0;
  const title = TABS.find((t) => (t.to === "/" ? loc.pathname === "/" : loc.pathname.startsWith(t.to)))?.label ?? "Command";

  return (
    <FiltersCtx.Provider value={{ window, setWindow, region, setRegion }}>
      <header className="sticky top-0 z-40 border-b border-line bg-canvas/85 backdrop-blur-md">
        <div className="mx-auto flex max-w-[1480px] items-center gap-6 px-4 py-3 sm:px-6">
          <Link to="/" className="flex shrink-0 items-center gap-2.5 text-ink">
            <Logo size={22} />
            <span className="text-[15px] font-medium tracking-tight">Blacktide</span>
          </Link>
          <nav className="no-scrollbar flex min-w-0 flex-1 gap-1 overflow-x-auto">
            {TABS.map((t) => (
              <NavLink key={t.to} to={t.to} end={t.to === "/"} className={({ isActive }) => clsx("pill whitespace-nowrap", isActive ? "pill-active" : "pill-idle")}>
                {t.label}
              </NavLink>
            ))}
          </nav>
          <div className="flex items-center gap-2">
            <form onSubmit={(e) => { e.preventDefault(); if (q.trim()) nav(`/vessels?q=${encodeURIComponent(q.trim())}`); }}
              className="hidden items-center gap-2 border border-line bg-panel px-2.5 py-1.5 transition-colors focus-within:border-ink/60 lg:flex">
              <Search size={14} className="text-ink-3" />
              <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Vessel, MMSI, IMO" className="w-40 bg-transparent text-[13px] outline-none placeholder:text-ink-3" />
              <kbd className="font-mono text-[10px] text-ink-3">↵</kbd>
            </form>
            <ThemeToggle />
            <button className="icon-btn relative" aria-label={`${urgent} urgent anomalies`} onClick={() => nav("/anomalies")}>
              <Bell size={15} />
              {urgent > 0 && <span className="absolute -right-1.5 -top-1.5 grid h-4 min-w-4 place-items-center bg-critical px-1 font-mono text-[9px] font-medium text-white">{urgent > 49 ? "50+" : urgent}</span>}
            </button>
            <button className="icon-btn" title={`${user?.username} (${user?.role}) — sign out`} onClick={logout}><LogOut size={14} /></button>
            <div className="grid h-8 w-8 place-items-center border border-line-2 bg-panel-2 font-mono text-[12px] text-ink" title={`${user?.username} · ${user?.role}`}>
              {user?.username.slice(0, 1).toUpperCase()}
            </div>
          </div>
        </div>
      </header>

      <div className="mx-auto max-w-[1480px] px-4 pb-14 pt-6 sm:px-6">
        <div className="mb-6 flex flex-wrap items-end justify-between gap-4">
          <div className="animate-rise">
            <div className="label mb-2 flex items-center gap-2"><span className="h-px w-6 bg-ink-3" />Blacktide / {title}</div>
            <StatusStrip />
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <FilterSelect icon={<MapPin size={13} />} label="Region" value={region} onChange={setRegion}
              options={Object.entries(REGIONS).map(([v, r]) => ({ value: v, label: r.label }))} />
            <FilterSelect icon={<CalendarRange size={13} />} label="Window" value={window} onChange={(v) => setWindow(v as Window)}
              options={[{ value: "1h", label: "Last hour" }, { value: "6h", label: "Last 6 hours" }, { value: "24h", label: "Last 24 hours" }]} />
          </div>
        </div>
        <Outlet />
      </div>
    </FiltersCtx.Provider>
  );
}
