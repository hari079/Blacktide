import clsx from "clsx";
import { useQuery } from "@tanstack/react-query";
import { Bell, CalendarRange, Gauge, LogOut, MapPinned, Search } from "lucide-react";
import { createContext, useContext, useState, type ReactNode } from "react";
import { NavLink, Outlet, useNavigate } from "react-router-dom";
import { api, type Page, type S } from "./api";
import { useAuth } from "./auth";

const TABS = [
  { to: "/", label: "Command" }, { to: "/map", label: "Live Map" }, { to: "/vessels", label: "Vessels" },
  { to: "/anomalies", label: "Anomalies" }, { to: "/investigations", label: "Investigations" }, { to: "/models", label: "Models" },
];

export type Window = "1h" | "6h" | "24h";
interface Filters { window: Window; setWindow: (w: Window) => void; region: string; setRegion: (r: string) => void }
const FiltersCtx = createContext<Filters>({ window: "1h", setWindow: () => {}, region: "all", setRegion: () => {} });
export const useFilters = () => useContext(FiltersCtx);

// bbox strings (min_lat,min_lon,max_lat,max_lon) for the configured AISStream regions
export const REGIONS: Record<string, { label: string; bbox?: string; center: [number, number]; zoom: number }> = {
  all: { label: "All regions", center: [20, 30], zoom: 2 },
  english_channel: { label: "English Channel", bbox: "48.5,-6.0,51.6,2.6", center: [50.3, -1.5], zoom: 6.3 },
  singapore_malacca: { label: "Singapore / Malacca", bbox: "-1.5,95.0,7.0,105.0", center: [2.5, 101], zoom: 5.5 },
  hormuz: { label: "Strait of Hormuz", bbox: "22.0,54.0,27.5,60.5", center: [25.5, 57], zoom: 6 },
  suez_red_sea: { label: "Suez / Red Sea", bbox: "12.0,32.0,31.5,44.0", center: [21, 38], zoom: 4.5 },
  india_west_coast: { label: "India west coast", bbox: "8.0,66.0,23.5,77.5", center: [16, 72], zoom: 5 },
};

function FilterPill({ icon, label, value, options, onChange }: {
  icon: ReactNode; label: string; value: string; options: { value: string; label: string }[]; onChange: (v: string) => void;
}) {
  return (
    <label className="relative flex cursor-pointer items-center gap-2 rounded-full border border-white/80 bg-white/80 px-4 py-2 text-sm shadow-sm backdrop-blur">
      <span className="text-ink-3">{icon}</span>
      <span className="text-ink-3">{label}:</span>
      <select value={value} onChange={(e) => onChange(e.target.value)}
        className="cursor-pointer appearance-none bg-transparent pr-1 font-medium text-ink outline-none">
        {options.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
    </label>
  );
}

export default function Layout() {
  const { user, logout } = useAuth();
  const nav = useNavigate();
  const [window, setWindow] = useState<Window>("1h");
  const [region, setRegion] = useState("all");
  const [q, setQ] = useState("");
  const open = useQuery({
    queryKey: ["anomalies-open-count"], refetchInterval: 30_000,
    queryFn: () => api<Page<S["Anomaly"]>>("/anomalies", { query: { status: "open", severity: ["high", "critical"], limit: 50 } }),
  });
  const urgent = open.data?.data.length ?? 0;

  return (
    <FiltersCtx.Provider value={{ window, setWindow, region, setRegion }}>
      <div className="mx-auto max-w-[1440px] px-4 pb-10 pt-5 sm:px-6">
        <header className="glass-strong mb-5 flex items-center justify-between gap-4 rounded-full px-4 py-2.5">
          <div className="flex items-center gap-2.5">
            <div className="grid h-9 w-9 place-items-center rounded-2xl bg-gradient-to-br from-brand-500 to-sky-400 text-white shadow-glow">
              <MapPinned size={18} />
            </div>
            <div className="hidden leading-tight md:block">
              <div className="text-[15px] font-semibold tracking-tight">AquaTrace</div>
              <div className="flex items-center gap-1.5 text-[11px] text-ink-3"><span className="live-dot" />live maritime intelligence</div>
            </div>
          </div>
          <nav className="no-scrollbar flex min-w-0 flex-1 justify-start gap-1 overflow-x-auto lg:justify-center">
            {TABS.map((t) => (
              <NavLink key={t.to} to={t.to} end={t.to === "/"} className={({ isActive }) => clsx("pill whitespace-nowrap", isActive ? "pill-active" : "pill-idle")}>
                {t.label}
              </NavLink>
            ))}
          </nav>
          <div className="flex items-center gap-2">
            <form onSubmit={(e) => { e.preventDefault(); if (q.trim()) nav(`/vessels?q=${encodeURIComponent(q.trim())}`); }}
              className="hidden items-center gap-2 rounded-full border border-ink/10 bg-white/80 px-3 py-1.5 lg:flex">
              <Search size={15} className="text-ink-3" />
              <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Vessel, MMSI, IMO…" className="w-40 bg-transparent text-sm outline-none" />
            </form>
            <button className="icon-btn relative" aria-label={`${urgent} urgent anomalies`} onClick={() => nav("/anomalies")}>
              <Bell size={16} />
              {urgent > 0 && <span className="absolute -right-0.5 -top-0.5 grid h-4 min-w-4 place-items-center rounded-full bg-critical px-1 text-[10px] font-bold text-white">{urgent > 49 ? "50+" : urgent}</span>}
            </button>
            <button className="icon-btn" title={`${user?.username} (${user?.role}) — sign out`} onClick={logout}><LogOut size={15} /></button>
            <div className="grid h-9 w-9 place-items-center rounded-full bg-gradient-to-br from-brand-200 to-sky-200 text-sm font-semibold text-brand-700">
              {user?.username.slice(0, 1).toUpperCase()}
            </div>
          </div>
        </header>

        <div className="mb-5 flex flex-wrap items-center justify-end gap-2">
          <FilterPill icon={<Gauge size={15} />} label="Region" value={region} onChange={setRegion}
            options={Object.entries(REGIONS).map(([v, r]) => ({ value: v, label: r.label }))} />
          <FilterPill icon={<CalendarRange size={15} />} label="Window" value={window} onChange={(v) => setWindow(v as Window)}
            options={[{ value: "1h", label: "Last hour" }, { value: "6h", label: "Last 6 hours" }, { value: "24h", label: "Last 24 hours" }]} />
        </div>
        <Outlet />
      </div>
    </FiltersCtx.Provider>
  );
}
