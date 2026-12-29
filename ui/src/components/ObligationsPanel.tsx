import { useState } from "react";
import type { Bundle, Duty } from "../bundle";
import { pretty, shortAcct } from "../format";

const SHOW = 8;

const cad = (v: number | null): string =>
  v == null ? "–" : `CAD ${v.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;

function statusChip(o: NonNullable<Bundle["case"]["obligations"]>) {
  if (!o.duties_checked) return <span className="chip chip-bad">duties not checked</span>;
  if ((o.open_duties ?? 0) > 0) return <span className="chip chip-warn">{pretty(o.status) || "obligations found"}</span>;
  return <span className="chip chip-ok">{pretty(o.status) || "no open duties"}</span>;
}

function DutyRow({ d, onSelectAccount }: { d: Duty; onSelectAccount: (id: string) => void }) {
  return (
    <tr>
      <td className="mono" title={d.cite ?? ""}>{d.duty ?? "?"}</td>
      <td>
        {d.party ? (
          <button className="linkish mono" title={d.party} onClick={() => onSelectAccount(d.party as string)}>
            {shortAcct(d.party)}
          </button>
        ) : <span className="muted">–</span>}
        {d.party_role ? <span className="muted small"> {pretty(d.party_role)}</span> : null}
        {d.alert_party ? <> <span className="chip chip-alert">alert party</span></> : null}
        {d.covers_alert ? <> <span className="chip chip-alert">includes the alert</span></> : null}
      </td>
      <td className="num" title={d.transaction_ids.map((t) => `tx:${t}`).join(" ")}>{d.n_tx}</td>
      <td className="num">{cad(d.total_cad)}</td>
      <td className="mono small">{d.deadline ?? "–"}</td>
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
  return (
    <section className="panel obligations" aria-labelledby="obl-h">
      <div className="panel-head">
        <h2 id="obl-h">Obligations</h2>
        <span className="muted small">duty check: rules as code, no model</span>
        {o ? statusChip(o) : null}
      </div>
      {!o ? (
        <p className="muted small">
          No duty check in this case file (it was recorded before the duty check ran in the
          workflow).
        </p>
      ) : (
        <>
          {o.error ? <p className="bad small">The duty check failed: {o.error}</p> : null}
          <div className="tiles">
            <div className="tile">
              <div className="tile-label">Open duties (alert)</div>
              <div className="tile-value">{o.open_duties ?? "–"}</div>
              <div className="tile-sub">
                {o.case_set_open_duties != null
                  ? `+ ${o.case_set_open_duties} on other case accounts (routine, not this alert's decision)`
                  : o.n_alert_party_duties != null
                    ? `${o.n_alert_party_duties} on the alert's parties`
                    : "reporting duties"}
              </div>
            </div>
            <div className="tile">
              <div className="tile-label">Need a human</div>
              <div className="tile-value">{o.needs_human_count ?? "–"}</div>
              <div className="tile-sub">
                {o.case_set_needs_human != null
                  ? `judgement groups on the alert's parties (+ ${o.case_set_needs_human} elsewhere)`
                  : "judgement items"}
              </div>
            </div>
            <div className="tile">
              <div className="tile-label">Data warnings</div>
              <div className="tile-value">{o.n_data_warnings ?? "–"}</div>
              <div className="tile-sub">inputs the rules lacked</div>
            </div>
          </div>

          {duties.length ? (
            <>
              <div className="subhead">
                <h3>Duties</h3>
                <span className="muted small">
                  alert's parties first · {duties.length < (o.open_duties ?? 0)
                    ? `${duties.length} of ${o.open_duties} in this file`
                    : `${duties.length}`}
                </span>
              </div>
              <div className="table-wrap">
                <table className="table duties">
                  <thead>
                    <tr><th>Duty</th><th>Party</th><th className="num">Tx</th><th className="num">Total</th><th>Due</th></tr>
                  </thead>
                  <tbody>
                    {shown.map((d, i) => <DutyRow key={`${d.cite ?? ""}-${i}`} d={d} onSelectAccount={onSelectAccount} />)}
                  </tbody>
                </table>
              </div>
              {duties.length > SHOW ? (
                <button className="btn ghost small" onClick={() => setAll((v) => !v)}>
                  {all ? "Show fewer" : `Show all ${duties.length}`}
                </button>
              ) : null}
            </>
          ) : null}

          {o.needs_human?.length ? (
            <>
              <div className="subhead"><h3>Needs a human</h3></div>
              <ul className="issues">
                {o.needs_human.map((g, i) => (
                  <li key={i} className="issue sev-medium">
                    <span className="sev">{g.n_items}</span>
                    <div>
                      <div><strong>{pretty(g.kind) || "item"}</strong>{g.reason ? `: ${g.reason}` : ""}</div>
                      <div className="muted small">
                        {g.n_items} item{g.n_items === 1 ? "" : "s"} · {g.n_tx} transaction{g.n_tx === 1 ? "" : "s"}
                        {g.covers_alert ? " · includes the alert" : ""}
                      </div>
                    </div>
                  </li>
                ))}
              </ul>
            </>
          ) : null}

          {o.data_warnings?.length ? (
            <>
              <div className="subhead"><h3>Data warnings</h3></div>
              <ul className="plain small">
                {o.data_warnings.map((w, i) => (
                  <li key={i}>
                    <span className="warn">{pretty(w.kind) || "warning"}</span>
                    {w.reason ? <span className="muted"> · {pretty(w.reason)}</span> : null}
                    {w.n_tx ? <span className="muted"> · {w.n_tx} transaction{w.n_tx === 1 ? "" : "s"}</span> : null}
                  </li>
                ))}
              </ul>
            </>
          ) : null}
          {o.not_evaluated?.length ? (
            <p className="muted small">Not evaluated by the rules: {o.not_evaluated.map(pretty).join(", ")}.</p>
          ) : null}
          <p className="muted small">The duty check lists duties for a person to weigh. Filing is a human decision.</p>
        </>
      )}
    </section>
  );
}
