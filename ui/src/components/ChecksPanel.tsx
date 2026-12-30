import type { Bundle } from "../bundle";
import { pretty } from "../format";
import { useNameOf } from "../names";
import { Row, SummaryList } from "./gov";

function vendorText(status: string | null) {
  if (status === "screened") return <>Screened</>;
  if (status === "partial") return <span className="app-error">Partly screened</span>;
  const t = pretty(status) || "not run";
  return <span className="app-secondary">{t.charAt(0).toUpperCase() + t.slice(1)}</span>;
}

/** The workflow's own gates and sessions: outside vendor screening (an orchestrator node, not an
 *  agent tool), the gateway's low-priority gate, each agent session's taint and its model. */
export function ChecksPanel({ bundle }: { bundle: Bundle }) {
  const nameOf = useNameOf();
  const c = bundle.case;
  const v = c.vendor_screening;
  const g = c.low_priority_gate;
  const sessions = c.session_taint;
  const models = c.models;
  const roles = Object.keys(models);
  if (!v && !g && !sessions.length && !roles.length) return null;

  const tainted = sessions.filter((s) => s.tainted);
  return (
    <>
      <h2 className="govuk-heading-m">Controls</h2>
      <SummaryList compact>
        <Row k="Vendor screen">
          {v ? (
            <>
              {vendorText(v.status)}, {v.n_screened ?? 0} of {v.n_parties ?? 0} parties{v.n_hits ? "" : ", no hits"}
              {v.n_hits ? <div className="app-error govuk-!-font-weight-bold">{v.n_hits} hit{v.n_hits === 1 ? "" : "s"}</div> : null}
              {v.results.filter((r) => r.hit).map((r, i) => (
                <div key={i}>
                  <span title={r.account ?? ""}>{nameOf(r.account)}</span>:{" "}
                  {r.matches.map((m) => [m.list, m.category].filter(Boolean).join(", ")).join("; ") || "hit"}
                </div>
              ))}
            </>
          ) : <span className="app-secondary">Not recorded</span>}
        </Row>
        <Row k="Low-priority gate">
          {g == null ? <span className="app-secondary">Not asked</span>
            : g.allowed ? "Allowed"
            : <span className="app-error" title={g.rule ?? ""}>{g.ran ? "Denied" : "Could not run"}</span>}
        </Row>
        <Row k="Agent sessions">
          {!sessions.length ? <span className="app-secondary">Not recorded</span>
            : tainted.length ? <span className="app-error">{tainted.length} of {sessions.length} read untrusted text</span>
            : <>{sessions.length} clean</>}
          {tainted.map((s, i) => (
            <div key={i} className="app-secondary">{pretty(s.agent_id)}: {[...s.launch, ...s.sources].map(pretty).join(", ")}</div>
          ))}
        </Row>
        <Row k="Models">
          {!roles.length ? <span className="app-secondary">Not recorded</span>
            : new Set(Object.values(models)).size === 1 ? <>{models[roles[0] as string]}, all agents</>
            : roles.map((r) => <div key={r}>{pretty(r)}: {models[r]}</div>)}
        </Row>
      </SummaryList>
    </>
  );
}
