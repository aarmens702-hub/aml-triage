import { useState } from "react";
import type { Bundle, Duty } from "../bundle";
import { pretty } from "../format";
import { useNameOf } from "../names";
import { Row, SummaryList } from "./gov";

const SHOW = 8;

const cad = (v: number | null): string =>
  v == null ? "–" : `CAD ${v.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;

function DutyRow({ d, onSelectAccount }: { d: Duty; onSelectAccount: (id: string) => void }) {
  const nameOf = useNameOf();
  const cell = "govuk-table__cell";
  return (
    <tr className="govuk-table__row">
      <td className={cell} title={d.cite ?? ""}>{d.duty ?? "?"}</td>
      <td className={cell}>
        {d.party ? (
          <button type="button" className="app-link-button" title={d.party} onClick={() => onSelectAccount(d.party as string)}>
            {nameOf(d.party)}
          </button>
        ) : <span className="app-secondary">–</span>}
        {d.party_role ? <span className="app-secondary"> {pretty(d.party_role)}</span> : null}
      </td>
      <td className={cell}>
        {d.alert_party ? "Alert party" : <span className="app-secondary">Other case account</span>}
        {d.covers_alert ? <span className="app-secondary">, includes the alert</span> : null}
      </td>
      <td className={`${cell} app-num`} title={d.transaction_ids.map((t) => `tx:${t}`).join(" ")}>{d.n_tx}</td>
      <td className={`${cell} app-num`}>{cad(d.total_cad)}</td>
      <td className={`${cell} app-nowrap`}>{d.deadline ?? "–"}</td>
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
  const head = <h2 className="govuk-heading-l govuk-!-margin-top-6">Reporting duties</h2>;
  if (!o) {
    return <>{head}<p className="govuk-body app-secondary">Not checked in this case file (recorded before the duty check was part of the workflow).</p></>;
  }
  return (
    <>
      {head}
      {o.error ? <p className="govuk-body app-error">The duty check failed: {o.error}</p> : null}
      {!o.duties_checked ? <p className="govuk-body app-error">Duties were not checked.</p> : null}
      <SummaryList>
        <Row k="Alert's parties">{o.open_duties ?? 0} open, {o.needs_human_count ?? 0} judgement items</Row>
        {o.case_set_open_duties != null ? (
          <Row k="Other accounts">{o.case_set_open_duties} open, {o.case_set_needs_human ?? 0} judgement items <span className="app-secondary">(routine, not part of this decision)</span></Row>
        ) : null}
        {o.n_data_warnings ? <Row k="Data warnings">{o.n_data_warnings}</Row> : null}
      </SummaryList>
      {duties.length ? (
        <>
          <div className="app-table-wrap" style={{ marginBottom: 8 }}>
            <table className="govuk-table govuk-!-font-size-16">
              <thead className="govuk-table__head">
                <tr className="govuk-table__row">
                  {["Duty", "Party", "Whose", "Payments", "Total", "Due"].map((h) => (
                    <th key={h} scope="col" className={`govuk-table__header${h === "Payments" || h === "Total" ? " app-num" : ""}`}>{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody className="govuk-table__body">
                {shown.map((d, i) => <DutyRow key={`${d.cite ?? ""}-${i}`} d={d} onSelectAccount={onSelectAccount} />)}
              </tbody>
            </table>
          </div>
          {duties.length > SHOW ? (
            <p className="govuk-body">
              <button type="button" className="app-link-button" onClick={() => setAll((v) => !v)}>
                {all ? "Show fewer duties" : `Show all ${duties.length}${duties.length < (o.open_duties ?? 0) ? ` of ${o.open_duties}` : ""} duties`}
              </button>
            </p>
          ) : null}
        </>
      ) : null}
      {o.needs_human?.length ? (
        <>
          <h3 className="govuk-heading-s">Judgement items</h3>
          <ul className="govuk-list govuk-list--bullet">
            {o.needs_human.map((g, i) => (
              <li key={i}>
                <strong>{pretty(g.kind) || "Item"}.</strong> {g.reason ?? ""}{" "}
                <span className="app-secondary">
                  ({g.n_items} item{g.n_items === 1 ? "" : "s"}, {g.n_tx} payment{g.n_tx === 1 ? "" : "s"}{g.covers_alert ? ", includes the alert" : ""})
                </span>
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {o.data_warnings?.length ? (
        <>
          <h3 className="govuk-heading-s">Data warnings</h3>
          <ul className="govuk-list govuk-list--bullet">
            {o.data_warnings.map((w, i) => (
              <li key={i}>
                {pretty(w.kind) || "Warning"}
                {w.reason ? <span className="app-secondary">: {pretty(w.reason)}</span> : null}
                {w.n_tx ? <span className="app-secondary"> ({w.n_tx} payment{w.n_tx === 1 ? "" : "s"})</span> : null}
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {o.not_evaluated?.length ? (
        <p className="govuk-body-s app-secondary">Not evaluated: {o.not_evaluated.map(pretty).join(", ")}.</p>
      ) : null}
    </>
  );
}
