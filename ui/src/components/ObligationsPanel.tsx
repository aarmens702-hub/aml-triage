import { useState } from "react";
import type { Bundle, Duty } from "../bundle";
import { pretty, shortAcct } from "../format";

const SHOW = 8;

const cad = (v: number | null): string =>
  v == null ? "–" : `CAD ${v.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;

function DutyRow({ d, onSelectAccount }: { d: Duty; onSelectAccount: (id: string) => void }) {
  return (
    <tr>
      <td title={d.cite ?? ""}>{d.duty ?? "?"}</td>
      <td>
        {d.party ? (
          <button className="linkish mono" title={d.party} onClick={() => onSelectAccount(d.party as string)}>
            {shortAcct(d.party)}
          </button>
        ) : <span className="muted">–</span>}
        {d.party_role ? <span className="faint"> {pretty(d.party_role)}</span> : null}
      </td>
      <td>
        {d.alert_party ? "Alert party" : <span className="muted">Other case account</span>}
        {d.covers_alert ? <span className="muted">, includes the alert</span> : null}
      </td>
      <td className="num" title={d.transaction_ids.map((t) => `tx:${t}`).join(" ")}>{d.n_tx}</td>
      <td className="num strong">{cad(d.total_cad)}</td>
      <td className="nowrap">{d.deadline ?? "–"}</td>
    </tr>
  );
}

/** The duty check (assistant/duties.py, rules as code, no model): what the case's transactions
 *  oblige a person to consider reporting. It files nothing. */
export function ObligationsPanel({ bundle, onSelectAccount }: {
  bundle: Bundle; onSelectAccount: (id: string) => void;
}) {
  const o = bundle.case.obligations;
  const [all, setAll] = useState(false);
  const duties = o?.duties ?? [];
  const shown = all ? duties : duties.slice(0, SHOW);
  const head = (
    <div className="section-h">
      <h2>Reporting duties</h2>
    </div>
  );
  if (!o) {
    return <section className="section">{head}<p className="muted" style={{ margin: 0 }}>Not checked in this case file (recorded before the duty check was part of the workflow).</p></section>;
  }
  return (
    <section className="section">
      {head}
      {o.error ? <p className="bad" style={{ marginTop: 0 }}>The duty check failed: {o.error}</p> : null}
      {!o.duties_checked ? <p className="bad" style={{ marginTop: 0 }}>Duties were not checked.</p> : null}
      <dl className="kv" style={{ marginBottom: 16 }}>
        <dt>Alert's parties</dt>
        <dd>{o.open_duties ?? 0} open, {o.needs_human_count ?? 0} to review</dd>
        {o.case_set_open_duties != null ? <>
          <dt>Other accounts</dt>
          <dd className="muted">{o.case_set_open_duties} open, {o.case_set_needs_human ?? 0} to review (routine, not part of this decision)</dd>
        </> : null}
        {o.n_data_warnings ? <><dt>Data warnings</dt><dd>{o.n_data_warnings}</dd></> : null}
      </dl>
      {duties.length ? (
        <>
          <div className="table-wrap">
            <table className="table compact duties">
              <thead>
                <tr><th>Duty</th><th>Party</th><th>Whose</th><th className="num">Payments</th><th className="num">Total</th><th>Due</th></tr>
              </thead>
              <tbody>
                {shown.map((d, i) => <DutyRow key={`${d.cite ?? ""}-${i}`} d={d} onSelectAccount={onSelectAccount} />)}
              </tbody>
            </table>
          </div>
          {duties.length > SHOW ? (
            <button className="btn small" style={{ marginTop: 10 }} onClick={() => setAll((v) => !v)}>
              {all ? "Show fewer" : `Show all ${duties.length}${duties.length < (o.open_duties ?? 0) ? ` of ${o.open_duties}` : ""}`}
            </button>
          ) : null}
        </>
      ) : null}
      {o.needs_human?.length ? (
        <>
          <div className="sources-h">Needs review</div>
          <ul className="issues">
            {o.needs_human.map((g, i) => (
              <li key={i} className="issue">
                <div style={{ color: "var(--fg)" }}><span className="strong">{pretty(g.kind) || "Item"}.</span> {g.reason ?? ""}</div>
                <div className="faint small">
                  {g.n_items} item{g.n_items === 1 ? "" : "s"}, {g.n_tx} payment{g.n_tx === 1 ? "" : "s"}
                  {g.covers_alert ? ", includes the alert" : ""}
                </div>
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {o.data_warnings?.length ? (
        <>
          <div className="sources-h">Data warnings</div>
          <ul className="plain">
            {o.data_warnings.map((w, i) => (
              <li key={i}>
                {pretty(w.kind) || "Warning"}
                {w.reason ? <span className="muted">: {pretty(w.reason)}</span> : null}
                {w.n_tx ? <span className="faint"> ({w.n_tx} payment{w.n_tx === 1 ? "" : "s"})</span> : null}
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {o.not_evaluated?.length ? (
        <p className="faint small">Not evaluated: {o.not_evaluated.map(pretty).join(", ")}.</p>
      ) : null}
    </section>
  );
}
