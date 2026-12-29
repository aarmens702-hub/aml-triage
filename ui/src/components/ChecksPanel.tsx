import type { Bundle } from "../bundle";
import { pretty, shortAcct } from "../format";

function vendorChip(status: string | null) {
  if (status === "screened") return <>Screened</>;
  if (status === "partial") return <span className="warn">Partly screened</span>;
  const t = pretty(status) || "not run";
  return <span className="muted">{t.charAt(0).toUpperCase() + t.slice(1)}</span>;
}

/** The workflow's own gates and sessions: outside vendor screening (an orchestrator node, not an
 *  agent tool), the gateway's low-priority gate, each agent session's taint and its model. */
export function ChecksPanel({ bundle }: { bundle: Bundle }) {
  const c = bundle.case;
  const v = c.vendor_screening;
  const g = c.low_priority_gate;
  const sessions = c.session_taint;
  const models = c.models;
  const roles = Object.keys(models);
  if (!v && !g && !sessions.length && !roles.length) return null;

  const tainted = sessions.filter((s) => s.tainted);
  return (
    <section className="section">
      <div className="section-h"><h2>Controls</h2></div>
      <dl className="kv">
        <dt>Vendor screen</dt>
        <dd>
          {v ? (
            <>
              {vendorChip(v.status)}{" "}
              <span className="muted">, {v.n_screened ?? 0} of {v.n_parties ?? 0} parties{v.n_hits ? "" : ", no hits"}</span>
              {v.n_hits ? <div className="bad">{v.n_hits} hit{v.n_hits === 1 ? "" : "s"}</div> : null}
              {v.results.filter((r) => r.hit).map((r, i) => (
                <div key={i} className="small">
                  <span className="mono" title={r.account ?? ""}>{shortAcct(r.account)}</span>:{" "}
                  {r.matches.map((m) => [m.list, m.category].filter(Boolean).join(" / ")).join(", ") || "hit"}
                </div>
              ))}
            </>
          ) : <span className="muted">Not recorded</span>}
        </dd>
        <dt>Low-priority gate</dt>
        <dd>
          {g == null ? <span className="muted">Not asked</span>
            : g.allowed ? "Allowed"
            : <span className="bad" title={g.rule ?? ""}>{g.ran ? "Denied" : "Could not run"}</span>}
        </dd>
        <dt>Agent sessions</dt>
        <dd>
          {!sessions.length ? <span className="muted">Not recorded</span>
            : tainted.length ? <span className="warn">{tainted.length} of {sessions.length} read untrusted text</span>
            : <span>{sessions.length} clean</span>}
          {tainted.map((s, i) => (
            <div key={i} className="small muted">{pretty(s.agent_id)}: {[...s.launch, ...s.sources].map(pretty).join(", ")}</div>
          ))}
        </dd>
        <dt>Models</dt>
        <dd>
          {!roles.length ? <span className="muted">Not recorded</span>
            : new Set(Object.values(models)).size === 1 ? <>{models[roles[0] as string]}, all agents</>
            : roles.map((r) => <div key={r} className="small">{pretty(r)}: {models[r]}</div>)}
        </dd>
      </dl>
    </section>
  );
}
