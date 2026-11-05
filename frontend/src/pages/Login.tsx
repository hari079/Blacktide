import { Anchor, Loader2, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { Navigate } from "react-router-dom";
import { useAuth } from "../auth";

export default function Login() {
  const { user, login } = useAuth();
  const [u, setU] = useState("");
  const [p, setP] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  if (user) return <Navigate to="/" replace />;
  return (
    <div className="grid min-h-full place-items-center px-4">
      <div className="glass-strong grid w-full max-w-4xl overflow-hidden md:grid-cols-2">
        <div className="relative hidden flex-col justify-between bg-gradient-to-br from-brand-700 via-brand-500 to-sky-500 p-10 text-white md:flex">
          <div className="absolute inset-0 opacity-30 [background:radial-gradient(circle_at_20%_20%,white,transparent_40%)]" />
          <div className="relative flex items-center gap-2 text-lg font-semibold"><Anchor size={20} /> AquaTrace</div>
          <div className="relative">
            <h1 className="text-3xl font-semibold leading-tight tracking-tight">Live maritime intelligence, every claim verified.</h1>
            <p className="mt-3 text-sm text-white/80">Real AIS from AISStream, explainable analytics, gated models and investigations checked against the database before release.</p>
          </div>
          <div className="relative flex items-center gap-2 text-xs text-white/80"><ShieldCheck size={14} /> JWT auth · signed agent messages · hash-chained audit</div>
        </div>
        <form className="space-y-4 p-10" onSubmit={async (e) => {
          e.preventDefault(); setBusy(true); setErr(null);
          try { await login(u, p); } catch (x) { setErr(x instanceof Error ? x.message : "Sign-in failed"); } finally { setBusy(false); }
        }}>
          <div>
            <h2 className="text-xl font-semibold tracking-tight">Sign in</h2>
            <p className="card-sub mt-1">Use an account created with <code className="font-mono text-xs">python -m services.api.v1.auth create-user</code>.</p>
          </div>
          <input className="input" placeholder="Username" autoComplete="username" value={u} onChange={(e) => setU(e.target.value)} />
          <input className="input" placeholder="Password" type="password" autoComplete="current-password" value={p} onChange={(e) => setP(e.target.value)} />
          {err && <div className="text-sm text-critical">{err}</div>}
          <button className="btn-primary w-full" disabled={busy || !u || !p}>{busy && <Loader2 size={15} className="animate-spin" />}Enter command centre</button>
        </form>
      </div>
    </div>
  );
}
