import type { Bundle } from "../bundle";
import { pretty, shortAcct } from "../format";

function vendorChip(status: string | null) {
  if (status === "screened") return <span className="chip chip-ok">screened</span>;
  if (status === "partial") return <span className="chip chip-warn">partly screened</span>;
  return <span className="chip">{pretty(status) || "not run"}</span>;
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
  const nTainted = sessions.filter((s) => s.tainted).length;
  if (!v && !g && !sessions.length && !roles.length) return null;

  return (
    <section className="panel checks-panel" aria-labelledby="checks-h">
      <div className="panel-head">
        <h2 id="checks-h">Workflow checks</h2>
        <span className="muted small">run by the orchestrator and the gateway, not by an agent</span>
      </div>
      <dl className="kv">
        <dt>Vendor screening</dt>
        <dd>
          {v ? (
            <>
              {vendorChip(v.status)}{" "}
              <span className="muted small">
                {v.n_screened ?? 0} of {v.n_parties ?? 0} alert parties screened
                {v.n_hits ? <> · <span className="bad">{v.n_hits} hit{v.n_hits === 1 ? "" : "s"}</span></> : " · no hits"}
                {v.trust === "untrusted" ? " · the vendor's reply is untrusted data" : ""}
              </span>
              {v.results.filter((r) => r.hit).map((r, i) => (
                <div key={i} className="small">
                  <span className="mono" title={r.account ?? ""}>{shortAcct(r.account)}</span>:{" "}
                  {r.matches.map((m) => [m.list, m.category].filter(Boolean).join(" / ")).join(", ") || "hit"}
                </div>
              ))}
              {v.data_warnings.map((w, i) => (
                <div key={i} className="muted small">{w.reason ?? pretty(w.kind)}</div>
              ))}
            </>
          ) : <span className="muted">not recorded</span>}
        </dd>
        <dt>Low-priority gate</dt>
        <dd>
          {g == null ? (
            <span className="muted">not asked: the draft recommendation was not low priority</span>
          ) : g.allowed ? (
            <span className="ok">✓ allowed{g.rule ? <span className="muted mono small"> {g.rule}</span> : null}</span>
          ) : (
            <span className="bad">
              ✗ {g.ran ? "denied" : "could not run"}
              {g.rule ? <span className="mono small"> {g.rule}</span> : null}
              <span className="muted small"> · the draft stays Escalate for review</span>
            </span>
          )}
        </dd>
        <dt>Sessions</dt>
        <dd>
          {sessions.length ? (
            nTainted ? <span className="warn">{nTainted} of {sessions.length} tainted</span>
              : <span className="ok">all {sessions.length} clean</span>
          ) : <span className="muted">not recorded</span>}
        </dd>
        <dt>Models</dt>
        <dd>
          {!roles.length ? <span className="muted">not recorded</span>
            : new Set(Object.values(models)).size === 1 ? (
              <span><span className="mono">{models[roles[0] as string]}</span>
                <span className="muted small"> for all {roles.length} roles</span></span>
            ) : roles.map((r, i) => (
              <span key={r} className="small">{i ? " · " : ""}{pretty(r)} <span className="mono">{models[r]}</span></span>
            ))}
        </dd>
      </dl>

      {sessions.length ? (
        <div className="table-wrap">
          <table className="table sessions">
            <thead><tr><th>Agent</th><th>Purpose</th><th>Model</th><th>Session</th></tr></thead>
            <tbody>
              {sessions.map((s, i) => (
                <tr key={`${s.agent_id}-${i}`}>
                  <td>{pretty(s.agent_id)}</td>
                  <td className="muted small">{pretty(s.purpose) || "–"}</td>
                  <td className="mono small">{models[s.role ?? s.agent_id] ?? "–"}</td>
                  <td>
                    {s.tainted ? (
                      <span className="chip chip-warn"
                        title={[...s.launch.map((x) => `started tainted: ${x}`), ...s.sources.map((x) => `tainted by: ${x}`)].join("\n")}>
                        tainted
                      </span>
                    ) : <span className="chip chip-ok">clean</span>}
                    {s.tainted && (s.launch.length || s.sources.length) ? (
                      <span className="muted small"> {[...s.launch, ...s.sources].map(pretty).join(", ")}</span>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      <p className="muted small">
        A tainted session has read untrusted text (memos, outside results); the gateway keeps it
        away from outside and vendor tools.
      </p>
    </section>
  );
}
