import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { CheckCircle2, XCircle } from "lucide-react";
import { api, fmt, type Envelope, type S } from "../api";
import { Card, CardHeader, ErrorBox, Spinner } from "../ui";

type M = S["ModelCardOut"];

export default function Models() {
  const q = useQuery({ queryKey: ["models"], queryFn: () => api<Envelope<M[]>>("/models") });
  if (q.isLoading) return <Spinner />;
  if (q.error) return <ErrorBox error={q.error} />;
  const latest = new Map<string, M>();
  for (const m of q.data!.data) if (m.is_promoted || !latest.has(m.name)) latest.set(m.name, m);
  return (
    <div className="grid gap-5 md:grid-cols-2 xl:grid-cols-3">
      {[...latest.values()].map((m) => {
        const g = m.gate as { metric: string; rule: string; model_value: number | null; baseline_value: number | null; passed: boolean };
        return (
          <Card key={m.name}>
            <CardHeader title={m.name.replace(/_/g, " ")} sub={`${m.task} · v${m.version}`} right={
              <span className={clsx("inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-xs font-semibold", m.is_promoted ? "bg-good/10 text-good" : "bg-ink/5 text-ink-2")}>
                {m.is_promoted ? <CheckCircle2 size={13} /> : <XCircle size={13} />}{m.is_promoted ? "Serving" : "Not promoted"}
              </span>} />
            <p className="text-xs text-ink-3">{m.algorithm}</p>
            {g.model_value != null && g.baseline_value != null && (
              <div className="mt-4 grid grid-cols-2 gap-3">
                <div className="rounded-2xl bg-brand-50 p-3"><div className="num text-xl">{fmt.num(g.model_value, 3)}</div><div className="label">model</div></div>
                <div className="rounded-2xl bg-panel-2 p-3"><div className="num text-xl text-ink-2">{fmt.num(g.baseline_value, 3)}</div><div className="label">baseline</div></div>
              </div>
            )}
            <div className={clsx("mt-3 flex items-start gap-1.5 text-xs", g.passed ? "text-good" : "text-critical")}>
              {g.passed ? <CheckCircle2 size={14} className="mt-px shrink-0" /> : <XCircle size={14} className="mt-px shrink-0" />}
              <span><b>Gate {g.passed ? "passed" : "failed"}</b>: {g.metric} — {g.rule}</span>
            </div>
            <ul className="mt-3 list-disc space-y-1 pl-4 text-xs text-ink-2">{m.limitations.slice(0, 2).map((l, i) => <li key={i}>{l}</li>)}</ul>
          </Card>
        );
      })}
    </div>
  );
}
