import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { ArrowRight, ArrowUpRight, Ban, Bot, Brain, Cable, Database, Fingerprint, GitBranch, Loader2, Radar as RadarIcon, Route, ScanSearch, ShieldCheck, Waves } from "lucide-react";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, fmt, type S } from "../api";
import { useAuth } from "../auth";
import { ThemeToggle } from "../theme";
import { REGIONS } from "../Layout";
import { BarSpark, CountUp, Logo, Meter, Radar, StatusPill } from "../ui";

/** Live numbers from the public health endpoints. Nothing on this page is simulated. */
function useLiveFeed() {
  const health = useQuery({ queryKey: ["landing-ingestion"], refetchInterval: 5000, queryFn: () => api<S["IngestionHealth"]>("/health/ingestion") });
  const latency = useQuery({
    queryKey: ["landing-latency"], refetchInterval: 5000,
    queryFn: () => api<{ samples: number; p50_ms: number | null; p95_ms: number | null; p99_ms: number | null }>("/health/latency"),
  });
  const producer = health.data?.instances.find((i) => i.instance.endsWith("-producer"));
  const writer = health.data?.instances.find((i) => !i.instance.endsWith("-producer"));
  const rate = producer ? Object.values(producer.messages_per_sec_60s).reduce((a, b) => a + b, 0) : null;
  const [history, setHistory] = useState<number[]>([]);
  useEffect(() => { if (rate != null) setHistory((h) => [...h.slice(-11), rate]); }, [rate, health.dataUpdatedAt]);
  const regions = Object.entries(writer?.messages_by_region ?? {}).sort((a, b) => b[1] - a[1]);
  return { health: health.data, latency: latency.data, writer, rate, history, regions, loading: health.isLoading };
}

function SignIn() {
  const { user, login } = useAuth();
  const nav = useNavigate();
  const [u, setU] = useState("");
  const [p, setP] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  if (user) {
    return (
      <div className="space-y-4">
        <div className="label">Signed in</div>
        <p className="text-sm text-ink-2">Continue as <b className="font-medium text-ink">{user.username}</b> ({user.role}).</p>
        <button className="btn-primary w-full" onClick={() => nav("/")}>Open command centre <ArrowRight size={14} /></button>
      </div>
    );
  }
  return (
    <form className="space-y-3" onSubmit={async (e) => {
      e.preventDefault(); setBusy(true); setErr(null);
      try { await login(u, p); nav("/"); } catch (x) { setErr(x instanceof Error ? x.message : "Sign-in failed"); } finally { setBusy(false); }
    }}>
      <div className="flex items-center justify-between">
        <div className="label">Operator sign-in</div>
        <StatusPill tone="muted">JWT · role-based</StatusPill>
      </div>
      <label className="block">
        <span className="label mb-1.5 block">Username</span>
        <input className="input" autoComplete="username" value={u} onChange={(e) => setU(e.target.value)} />
      </label>
      <label className="block">
        <span className="label mb-1.5 block">Password</span>
        <input className="input" type="password" autoComplete="current-password" value={p} onChange={(e) => setP(e.target.value)} />
      </label>
      {err && <div className="border border-critical/30 bg-critical/5 px-3 py-2 text-[13px] text-critical">{err}</div>}
      <button className="btn-primary w-full !py-2.5" disabled={busy || !u || !p}>
        {busy ? <Loader2 size={14} className="animate-spin" /> : null}Enter command centre {!busy && <ArrowRight size={14} />}
      </button>
      <p className="text-[11.5px] leading-relaxed text-ink-3">
        Accounts are issued by an administrator with <code className="font-mono text-ink-2">services.api.v1.auth create-user</code>.
      </p>
    </form>
  );
}

function Tile({ label, right, children, className, i = 0 }: { label: ReactNode; right?: ReactNode; children: ReactNode; className?: string; i?: number }) {
  return (
    <div className={clsx("glass frame p-5", className)} style={{ ["--i" as string]: i }}>
      <div className="mb-5 flex items-center justify-between gap-2">
        <span className="label flex items-center gap-2">{label}</span>{right}
      </div>
      {children}
    </div>
  );
}

function LiveBento() {
  const f = useLiveFeed();
  const ok = f.health?.status === "ok";
  const accepted = f.writer ? 1 - (f.writer.reject_rate ?? 0) : null;
  const maxRegion = f.regions[0]?.[1] ?? 1;
  const blips = useMemo(() => f.regions.slice(0, 9).map((_, i) => {
    const a = (i * 137.5 * Math.PI) / 180;
    const r = 14 + ((i * 29) % 30);
    return { x: 50 + Math.cos(a) * r, y: 50 + Math.sin(a) * r };
  }), [f.regions]);
  return (
    <div className="stagger grid gap-px border border-line bg-line lg:grid-cols-12">
      <Tile i={0} className="lg:col-span-4 !border-0" label={<><RadarIcon size={12} />Real-time surveillance</>}
        right={<StatusPill tone={ok ? "good" : "warning"} pulse>{ok ? "Online" : f.health?.status ?? "…"}</StatusPill>}>
        <div className="flex items-end justify-between gap-4">
          <div>
            <CountUp value={f.health?.active_vessels.last_5_min} className="num display block text-[52px] leading-none" />
            <div className="mt-2 text-[12px] text-ink-3">vessels reporting in the last 5 minutes</div>
          </div>
          <BarSpark values={f.history.length ? f.history : [0]} />
        </div>
      </Tile>
      <Tile i={1} className="lg:col-span-4 !border-0" label={<><Cable size={12} />Stream throughput</>}>
        <div className="flex items-baseline gap-2">
          <CountUp value={f.rate} decimals={1} className="num display text-[52px] leading-none" />
          <span className="font-mono text-[12px] text-ink-3">MSG/S</span>
        </div>
        <div className="mt-4 grid grid-cols-2 border-t border-line pt-3 text-[12px]">
          <div><div className="label">positions · 5 min</div><CountUp value={f.health?.positions_last_5_min} className="num mt-1 block text-[18px]" /></div>
          <div><div className="label">active · 1 h</div><CountUp value={f.health?.active_vessels.last_60_min} className="num mt-1 block text-[18px]" /></div>
        </div>
      </Tile>
      <Tile i={2} className="lg:col-span-4 !border-0" label={<><span className="h-1.5 w-1.5 rounded-full bg-ink animate-blink" />Latency</>}>
        <div className="text-center">
          <div className="num display text-[52px] leading-none">
            {f.latency?.p50_ms != null ? <><CountUp value={f.latency.p50_ms} /><span className="text-[22px] text-ink-3"> ms</span></> : "—"}
          </div>
          <div className="mt-2 text-[12px] text-ink-3">median, from the AIS feed socket to the API</div>
        </div>
        <div className="mt-4 flex justify-between border-t border-line pt-3 font-mono text-[11px] text-ink-3">
          <span>P95 {fmt.num(f.latency?.p95_ms, 0)} ms</span><span>P99 {fmt.num(f.latency?.p99_ms, 0)} ms</span><span>{fmt.int(f.latency?.samples)} samples</span>
        </div>
      </Tile>
      <Tile i={3} className="lg:col-span-3 !border-0" label={<><Waves size={12} />Regions online</>}>
        <div className="flex items-center justify-between">
          <Radar size={112} blips={blips} />
          <div className="text-right">
            <CountUp value={f.regions.length} className="num display block text-[52px] leading-none" />
            <div className="label mt-2">of {Object.keys(REGIONS).length - 1} subscribed</div>
          </div>
        </div>
      </Tile>
      <Tile i={4} className="lg:col-span-3 !border-0" label={<><ShieldCheck size={12} />Data accepted</>}>
        <div className="num display text-[52px] leading-none">{accepted == null ? "—" : `${(accepted * 100).toFixed(2)}%`}</div>
        <div className="mt-4 flex h-14 gap-[3px]" aria-hidden>
          {Array.from({ length: 14 }, (_, i) => (
            <div key={i} className="flex-1 origin-bottom animate-grow bg-ink" style={{ animationDelay: `${i * 45}ms`, opacity: i === 13 && accepted != null && accepted < 1 ? 0.35 : 1 }} />
          ))}
        </div>
        <div className="mt-2 text-[12px] text-ink-3">reports passing validation (range, duplicate, jump checks)</div>
      </Tile>
      <Tile i={5} className="lg:col-span-6 !border-0" label={<><Route size={12} />Coverage by region</>}
        right={<span className="font-mono text-[11px] text-ink-3">messages since start</span>}>
        <div className="grid gap-3 sm:grid-cols-2">
          {f.regions.slice(0, 8).map(([id, n], k) => (
            <Meter key={id} label={REGIONS[id]?.label ?? id.replace(/_/g, " ")} value={n} max={maxRegion} delay={k * 80} />
          ))}
          {!f.regions.length && <div className="text-sm text-ink-3">{f.loading ? "Connecting to the feed…" : "No regional data yet."}</div>}
        </div>
      </Tile>
    </div>
  );
}

const CAPABILITIES = [
  { n: "1.1", icon: RadarIcon, title: "Live multi-region tracking", text: "Fifteen subscribed regions stream through Kafka to a live map that clusters thousands of vessels and typically updates each one in under a quarter of a second." },
  { n: "1.2", icon: ScanSearch, title: "Explainable anomaly detection", text: "Fifteen rule detectors and an Isolation Forest flag collisions, dark periods, spoofed jumps and rendezvous, each with the evidence behind it." },
  { n: "1.3", icon: Route, title: "Trajectory forecasting", text: "Transformer and LSTM models forecast positions up to an hour ahead, with calibrated uncertainty cones, and are only served after beating Kalman." },
  { n: "1.4", icon: GitBranch, title: "Learned shipping lanes", text: "HDBSCAN learns lanes and their direction from real traffic, so off-lane and wrong-way movement stands out." },
  { n: "1.5", icon: Brain, title: "Multi-agent investigations", text: "Eleven cooperating agents plan the checks a question needs, gather typed evidence about one ship or a whole sea area, and an independent validator re-runs every statement's query before release." },
  { n: "1.6", icon: Database, title: "Replayable data backbone", text: "Raw frames stay in Kafka for three days, and Spark computes rolling five-minute fleet metrics alongside the live path." },
];

function Glyph({ k }: { k: number }) {
  // Small line drawings, one per capability, animated with a moving dash.
  const common = { fill: "none", stroke: "rgb(var(--ink-2))", strokeWidth: 1 };
  return (
    <svg viewBox="0 0 120 70" className="h-20 w-full" aria-hidden>
      {k === 0 && <>{[30, 20, 10].map((r) => <circle key={r} cx="60" cy="35" r={r} {...common} />)}<path d="M60 35 L88 22" stroke="rgb(var(--ink))" strokeWidth="1.2" className="flow-line" /></>}
      {k === 1 && <><path d="M10 50 L35 40 L55 46 L72 18 L90 38 L110 30" {...common} /><circle cx="72" cy="18" r="4" fill="none" stroke="rgb(var(--critical))" /></>}
      {k === 2 && <><path d="M10 55 C 30 55, 40 30, 60 30" {...common} /><path d="M60 30 C 80 30, 95 18, 112 12" stroke="rgb(var(--ink))" strokeWidth="1.2" fill="none" className="flow-line" /><path d="M60 30 L112 4 M60 30 L112 22" stroke="rgb(var(--line-2))" strokeWidth="0.8" /></>}
      {k === 3 && <>{[0, 1, 2].map((i) => <path key={i} d={`M5 ${20 + i * 15} C 40 ${10 + i * 15}, 80 ${30 + i * 15}, 115 ${20 + i * 15}`} {...common} />)}<path d="M5 35 C 40 25, 80 45, 115 35" stroke="rgb(var(--ink))" strokeWidth="1.2" fill="none" className="flow-line" /></>}
      {k === 4 && <><rect x="20" y="12" width="30" height="20" {...common} /><rect x="70" y="12" width="30" height="20" {...common} /><rect x="45" y="44" width="30" height="18" stroke="rgb(var(--ink))" fill="none" /><path d="M35 32 L60 44 M85 32 L60 44" stroke="rgb(var(--ink))" className="flow-line" fill="none" /></>}
      {k === 5 && <>{[0, 1, 2, 3, 4].map((i) => <rect key={i} x={12 + i * 20} y={20} width="14" height="30" {...common} />)}<path d="M5 35 H115" stroke="rgb(var(--ink))" className="flow-line" fill="none" /></>}
    </svg>
  );
}

const PIPELINE = ["Open Waters AIS", "Producer", "Kafka ais.raw", "Writer", "TimescaleDB", "API · WebSocket"];

// The agent picture on the landing page: a question travelling through the agents.
const AGENT_NODES: [string, number, number][] = [
  ["Question", 40, 110], ["Orchestrator", 165, 110], ["Planner", 290, 110], ["Fleet", 430, 45],
  ["Data quality", 430, 110], ["Analytics", 430, 160], ["Route intel.", 430, 210],
  ["Investigation", 600, 110], ["Explainability", 730, 110], ["Validator", 860, 110], ["Answer", 980, 110],
];
const AGENT_PATHS = [
  "M40 110 H290 C 350 110, 360 45, 430 45 C 520 45, 540 110, 600 110 H980",
  "M40 110 H290 C 350 110, 360 160, 430 160 C 510 160, 530 110, 600 110 H980",
];
const AGENT_POINTS = [
  { icon: Bot, title: "Planned, then gathered", text: "A planner turns each question into a checked task graph. Specialists then run short tool loops over traffic, warnings, risk, speeds, movement and port calls, stopping once nothing is left to check." },
  { icon: Fingerprint, title: "Zero trust between agents", text: "Every message is signed with a per-agent key and checked against an allow-list, with replay protection and a hash-chained audit log." },
  { icon: ShieldCheck, title: "Nothing unverified is released", text: "Every fact carries the query that produced it. The validator re-runs it; a mismatch is sent back to be re-queried or dropped, at most twice, and anything still wrong withholds the report." },
  { icon: Ban, title: "Honest about limits", text: "Questions no tool can check, such as weather or ship owners, are declined with the reason and suggestions, never guessed." },
];

function AgentFlow() {
  return (
    <svg viewBox="0 0 1020 240" className="h-auto w-full" role="img" aria-label="A question passing through the agents">
      {AGENT_PATHS.map((d, i) => (
        <g key={i}>
          <path d={d} fill="none" stroke="rgb(var(--line-2))" strokeWidth="1" />
          <path d={d} fill="none" stroke="rgb(var(--ink))" strokeWidth="1.2" className="flow-line" opacity={0.55} />
          <circle r="3.5" fill="rgb(var(--ink))">
            <animateMotion dur={`${5 + i * 1.3}s`} repeatCount="indefinite" path={d} begin={`${i * 1.6}s`} />
          </circle>
        </g>
      ))}
      <path d="M290 110 C 350 110, 360 210, 430 210 C 510 210, 530 110, 600 110" fill="none" stroke="rgb(var(--line-2))" strokeWidth="1" />
      <path d="M290 110 H600" fill="none" stroke="rgb(var(--line-2))" strokeWidth="1" />
      <path d="M860 95 C 860 62, 600 62, 600 92" fill="none" stroke="rgb(var(--warning))" strokeOpacity={0.7} strokeWidth="1" strokeDasharray="4 4" />
      <text x={730} y={60} textAnchor="middle" className="fill-ink-2 font-mono text-[9.5px] uppercase tracking-[0.12em]">mismatch → re-check, ≤ 2</text>
      {AGENT_NODES.map(([label, x, y], i) => {
        const edge = i === 0 || i === AGENT_NODES.length - 1;
        const w = edge ? 76 : 104;
        return (
          <g key={label} transform={`translate(${x - w / 2} ${y - 15})`}>
            <rect width={w} height={30} fill={edge ? "rgb(var(--ink))" : "rgb(var(--panel))"} stroke={label === "Validator" ? "rgb(var(--good))" : "rgb(var(--line-2))"} />
            <text x={w / 2} y={19.5} textAnchor="middle" className={edge ? "fill-canvas text-[11.5px] font-medium" : "fill-ink text-[11.5px]"}>{label}</text>
          </g>
        );
      })}
      <text x={380} y={20} className="fill-ink-3 font-mono text-[9.5px] uppercase tracking-[0.14em]">fleet tasks</text>
      <text x={380} y={238} className="fill-ink-3 font-mono text-[9.5px] uppercase tracking-[0.14em]">ship tasks</text>
    </svg>
  );
}

export default function Landing() {
  const { user } = useAuth();
  return (
    <div className="min-h-screen">
      <header className="sticky top-0 z-40 border-b border-line bg-canvas/80 backdrop-blur-md">
        <div className="mx-auto flex max-w-[1280px] items-center gap-6 px-5 py-3.5">
          <a href="#top" className="flex items-center gap-2.5 text-ink"><Logo size={22} /><span className="text-[15px] font-medium tracking-tight">Blacktide</span></a>
          <nav className="hidden gap-1 md:flex">
            {[["#live", "Live"], ["#capabilities", "Capabilities"], ["#agents", "Agents"], ["#pipeline", "Pipeline"]].map(([h, l]) => <a key={h} href={h} className="pill pill-idle">{l}</a>)}
          </nav>
          <div className="ml-auto flex items-center gap-2">
            <ThemeToggle />
            <a href="#signin" className="btn-ghost !py-1.5">Sign in</a>
            {user && <Link to="/" className="btn-primary !py-1.5">Command centre <ArrowUpRight size={14} /></Link>}
          </div>
        </div>
      </header>

      <main id="top" className="mx-auto max-w-[1280px] px-5">
        <section className="relative grid gap-10 py-16 lg:grid-cols-[1.15fr_0.85fr] lg:py-24">
          <div className="pointer-events-none absolute inset-x-0 top-0 h-px overflow-hidden"><div className="h-px w-1/3 animate-scan bg-gradient-to-r from-transparent via-ink/60 to-transparent" /></div>
          <div className="animate-rise">
            <div className="label mb-6 flex items-center gap-2"><span className="live-dot" /> Live maritime intelligence</div>
            <h1 className="display text-[44px] leading-[1.02] text-ink sm:text-[64px] lg:text-[76px]">One ocean.<br /><span className="text-ink-3">Every vessel</span> in view.</h1>
            <p className="mt-6 max-w-xl text-[15px] leading-relaxed text-ink-2">
              Blacktide turns the open AIS feed into tracks, forecasts and verified findings in real time:
              explainable detectors, gated machine-learning models and investigations that cite every fact.
            </p>
            <div className="mt-8 flex flex-wrap gap-2">
              <a href="#signin" className="btn-primary">Enter command centre <ArrowRight size={14} /></a>
              <a href="#live" className="btn-ghost">See the live feed</a>
            </div>
            <div className="mt-12 grid max-w-lg grid-cols-3 border-t border-line pt-5">
              {[["15", "AIS regions"], ["22", "cooperating agents"], ["8", "gated models"]].map(([n, l]) => (
                <div key={l}><div className="num display text-[30px]">{n}</div><div className="label mt-1">{l}</div></div>
              ))}
            </div>
          </div>
          <div id="signin" className="glass frame animate-rise self-start p-6 [animation-delay:120ms]">
            <div className="mb-6 flex items-center gap-3 border-b border-line pb-5">
              <div className="grid h-10 w-10 place-items-center border border-line-2"><Logo size={20} /></div>
              <div>
                <div className="text-[15px] font-medium">Command centre</div>
                <div className="text-[12px] text-ink-3">Authorised operators only</div>
              </div>
            </div>
            <SignIn />
          </div>
        </section>

        <section id="live" className="py-14">
          <div className="mb-8 flex flex-wrap items-end justify-between gap-4">
            <div>
              <div className="label mb-3 flex items-center gap-2"><span className="h-px w-6 bg-ink-3" />Live from the feed</div>
              <h2 className="display text-[36px] leading-tight sm:text-[44px]">Real numbers, updated<br />every five seconds.</h2>
            </div>
            <p className="max-w-sm text-[13.5px] leading-relaxed text-ink-3">Read directly from the ingestion health and latency endpoints of this deployment. Nothing here is simulated.</p>
          </div>
          <LiveBento />
        </section>

        <section id="capabilities" className="py-14">
          <div className="mb-10 text-center">
            <div className="label mb-3">Capabilities</div>
            <h2 className="display text-[36px] leading-tight sm:text-[44px]">Built for the open sea</h2>
          </div>
          <div className="grid gap-px border border-line bg-line sm:grid-cols-2 lg:grid-cols-3">
            {CAPABILITIES.map((c, k) => (
              <article key={c.n} className="group frame bg-panel p-6 transition-colors hover:bg-panel-2">
                <div className="flex items-center justify-between">
                  <span className="font-mono text-[11px] text-ink-3">{c.n}</span>
                  <c.icon size={15} className="text-ink-3 transition-colors group-hover:text-ink" />
                </div>
                <h3 className="mt-4 text-[17px] font-medium tracking-tight">{c.title}</h3>
                <p className="mt-2 text-[13px] leading-relaxed text-ink-3">{c.text}</p>
                <div className="mt-6 opacity-70 transition-opacity group-hover:opacity-100"><Glyph k={k} /></div>
              </article>
            ))}
          </div>
        </section>

        <section id="agents" className="py-14">
          <div className="mb-8 flex flex-wrap items-end justify-between gap-4">
            <div>
              <div className="label mb-3 flex items-center gap-2"><span className="h-px w-6 bg-ink-3" />Multi-agent investigations</div>
              <h2 className="display text-[36px] leading-tight sm:text-[44px]">Ask anything about the sea.<br /><span className="text-ink-3">Agents answer, a validator checks.</span></h2>
            </div>
            <p className="max-w-sm text-[13.5px] leading-relaxed text-ink-3">
              Eleven investigation agents work together on each question, fed by eleven always-on data agents that can also start a verified brief on their own when they spot something severe.
              Watch every agent and every signed message live in the Agents tab.
            </p>
          </div>
          <div className="glass frame p-6">
            <AgentFlow />
            <div className="mt-6 flex flex-wrap gap-1.5">
              {["Which ships are the fastest right now?", "How busy is the North Sea?", "Riskiest tankers in the Mediterranean?", "Did 'WATCHDOG' go dark?"].map((q) => (
                <span key={q} className="chip normal-case tracking-normal">“{q}”</span>
              ))}
            </div>
          </div>
          <div className="mt-px grid gap-px border border-t-0 border-line bg-line sm:grid-cols-2 lg:grid-cols-4">
            {AGENT_POINTS.map((p) => (
              <article key={p.title} className="group frame bg-panel p-6 transition-colors hover:bg-panel-2">
                <p.icon size={16} className="text-ink-3 transition-colors group-hover:text-ink" />
                <h3 className="mt-4 text-[16px] font-medium tracking-tight">{p.title}</h3>
                <p className="mt-2 text-[13px] leading-relaxed text-ink-3">{p.text}</p>
              </article>
            ))}
          </div>
        </section>

        <section id="pipeline" className="py-14">
          <div className="glass frame overflow-hidden p-8">
            <div className="label mb-3">Pipeline</div>
            <h2 className="display max-w-2xl text-[30px] leading-tight sm:text-[38px]">From radio report to your screen, typically in under a quarter of a second.</h2>
            <div className="mt-10 grid gap-3 md:grid-cols-6">
              {PIPELINE.map((s, k) => (
                <div key={s} className="relative">
                  <div className="border border-line-2 bg-panel-2 px-3 py-4 text-center animate-rise" style={{ animationDelay: `${k * 90}ms` }}>
                    <div className="font-mono text-[10px] text-ink-3">0{k + 1}</div>
                    <div className="mt-1 text-[13px] font-medium">{s}</div>
                  </div>
                  {k < PIPELINE.length - 1 && (
                    <svg className="absolute -right-3 top-1/2 hidden h-2 w-3 -translate-y-1/2 md:block" viewBox="0 0 12 8" aria-hidden>
                      <path d="M0 4 H12" stroke="rgb(var(--ink))" strokeWidth="1" className="flow-line" />
                    </svg>
                  )}
                </div>
              ))}
            </div>
            <div className="mt-6 grid gap-3 font-mono text-[11px] uppercase tracking-wider text-ink-3 md:grid-cols-3">
              <div className="border-t border-line pt-3">Kafka · keyed by MMSI · replayable 3 days</div>
              <div className="border-t border-line pt-3">Spark · 5-minute sliding windows</div>
              <div className="border-t border-line pt-3">Validator · every claim re-queried</div>
            </div>
          </div>
        </section>
      </main>

      <footer className="mt-10 border-t border-line">
        <div className="mx-auto flex max-w-[1280px] flex-wrap items-center justify-between gap-4 px-5 py-8 text-[12px] text-ink-3">
          <div className="flex items-center gap-2 text-ink-2"><Logo size={16} /> Blacktide</div>
          <div>Live data: Open Waters AIS (Kystverket NLOD, BarentsWatch, Digitraffic CC BY 4.0, AISHub, volunteers) · Historical: Danish Maritime Authority · Map © OpenStreetMap contributors, © CARTO</div>
        </div>
      </footer>
    </div>
  );
}
