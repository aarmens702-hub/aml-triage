import type { ReactNode } from "react";
import { roundsText, type Bundle } from "../bundle";
import { DECISION_LABEL, REC_LABEL, amountText, longDate, pretty, score, shortAcct, topShare } from "../format";
import { Crumbs, Row, SummaryList, Tag } from "./gov";

/** Page header: breadcrumbs, the alert as caption, its amount as the title, the case status,
 *  and the analyst's buttons on the right (MOJ page header actions). */
export function CaseHeader({ bundle, crumbs, actions, decided, assignee }: {
  bundle: Bundle;
  crumbs?: { label: string; href?: string }[];
  actions?: ReactNode;
  /** the analyst's decision, if made */
  decided?: string | null;
  assignee?: string | null;
}) {
  const a = bundle.case.alert;
  return (
    <>
      {crumbs ? <Crumbs items={crumbs} /> : null}
      <div className="moj-page-header-actions app-case-header">
        <div className="moj-page-header-actions__title">
          <span className="govuk-caption-l">
            Alert {a.tx_id ?? "–"}, {a.payment_format ?? "payment"}, {longDate(a.timestamp)}
          </span>
          <h1 className="govuk-heading-xl">{amountText(a.amount, a.currency)}</h1>
          <p className="govuk-body govuk-!-margin-bottom-0">
            <Tag colour={decided === "escalate" ? "orange" : decided ? "grey" : "blue"}>
              {decided ? DECISION_LABEL[decided] : "Awaiting decision"}
            </Tag>
            {assignee ? <span className="app-secondary"> Assigned to {assignee}</span> : null}
          </p>
        </div>
        {actions ? <div className="moj-page-header-actions__actions">{actions}</div> : null}
      </div>
    </>
  );
}

/** The facts an analyst reads first, as a summary list. */
export function CaseFacts({ bundle, onSelectTx, onSelectAccount }: {
  bundle: Bundle;
  onSelectTx: (txId: number) => void;
  onSelectAccount: (id: string) => void;
}) {
  const c = bundle.case;
  const a = c.alert;
  const typ = c.typology;
  const v = bundle.report.verifier;
  const o = c.obligations;
  const nCites = v.n_pass + v.n_fail + v.n_unchecked;
  const acct = (id: string | null) => (
    <button type="button" className="app-link-button" title={id ?? ""} onClick={() => id && onSelectAccount(id)}>{shortAcct(id)}</button>
  );
  return (
    <SummaryList>
      <Row k="Payment">
        {a.tx_id != null ? <button type="button" className="app-link-button" onClick={() => onSelectTx(a.tx_id as number)}>{a.tx_id}</button> : "–"}
        {" "}from {acct(a.from_account)} to {acct(a.to_account)}
      </Row>
      <Row k="Agents recommend">
        {c.recommendation === "escalate_for_review" ? <strong>{REC_LABEL[c.recommendation]}</strong> : REC_LABEL[c.recommendation]}
      </Row>
      <Row k="Typology">
        {typ.name ? pretty(typ.name) : <span className="app-secondary">Not named</span>}
        {typ.verifier_agrees === false ? <span className="app-error">, disputed by the blind re-check ({pretty(typ.verifier_name) || "other"})</span> : null}
      </Row>
      <Row k="Model risk">{topShare(c.triage.percentile)} of alerts</Row>
      <Row k="Citations">
        {nCites === 0 ? <span className="app-secondary">None</span>
          : v.n_fail ? <strong className="app-error">{v.n_fail} of {nCites} do not match the ledger</strong>
          : `All ${nCites} match the ledger`}
      </Row>
      <Row k="Reporting duties">
        {!o ? <span className="app-secondary">Not checked</span>
          : o.open_duties ? `${o.open_duties} open for the alert's parties` : o.needs_human_count ? `${o.needs_human_count} judgement ${o.needs_human_count === 1 ? "item" : "items"}` : "None"}
      </Row>
    </SummaryList>
  );
}

const cap = (t: string) => t.charAt(0).toUpperCase() + t.slice(1);

const SEV_TAG = { high: "red", medium: "orange", low: "grey" } as const;

/** The Summary tab's right column: open issues, then where the case came from. */
export function CaseSide({ bundle, source }: { bundle: Bundle; source?: string }) {
  const c = bundle.case;
  const run = c.run;
  return (
    <>
      <h2 className="govuk-heading-m">Open issues</h2>
      {c.open_issues.length === 0 ? <p className="govuk-body app-secondary">None.</p> : (
        <ul className="app-issues">
          {c.open_issues.map((i) => (
            <li key={i.id}>
              <p className="govuk-body govuk-!-margin-bottom-1">
                <Tag colour={SEV_TAG[i.severity as keyof typeof SEV_TAG] ?? "grey"}>{i.severity.charAt(0).toUpperCase() + i.severity.slice(1)}</Tag>{" "}
                {i.text}
              </p>
              <p className="govuk-body-s app-secondary govuk-!-margin-bottom-0">
                Raised by {i.raised_by ? pretty(i.raised_by) : "the checks"}{i.rounds?.length ? `, ${roundsText(i.rounds)}` : ""}
              </p>
            </li>
          ))}
        </ul>
      )}

      <h2 className="govuk-heading-m">Case details</h2>
      <SummaryList compact>
        <Row k="Case">{c.case_id}</Row>
        {source ? <Row k="Source">{source}</Row> : null}
        <Row k="Accounts">{c.accounts.length} in the case set</Row>
        {run.wall_s ? <Row k="Investigation">{Math.round(run.wall_s / 60)} min{run.model ? `, ${run.model}` : ""}</Row> : null}
      </SummaryList>
    </>
  );
}

/** Investigation log: how each agent named the typology, and the raw triage scores. */
export function TypologyVotes({ bundle }: { bundle: Bundle }) {
  const c = bundle.case;
  const t = c.triage;
  const typ = c.typology;
  const views = Object.entries(typ.views);
  return (
    <>
      <h2 className="govuk-heading-m">Typology and scores</h2>
      <SummaryList compact>
        {views.map(([who, name]) => (
          <Row key={who} k={cap(pretty(who))}>
            {name === typ.name ? pretty(name) : <span className="app-error">{pretty(name)}</span>}
          </Row>
        ))}
        <Row k="Blind re-check">
          {typ.verifier_agrees == null ? "Not run" : typ.verifier_agrees ? "Agrees"
            : <span className="app-error">Disagrees: {pretty(typ.verifier_name) || "other"}</span>}
        </Row>
        {typ.confidence != null ? <Row k="Confidence">{Math.round(typ.confidence * 100)}%</Row> : null}
        <Row k="Re-ranker">{score(t.reranker_score)}, percentile {t.percentile == null ? "–" : t.percentile.toFixed(1)}</Row>
        <Row k="Detector">{score(t.detector_score)}</Row>
        {t.rank != null && t.of != null ? <Row k="Rank">{t.rank.toLocaleString()} of {t.of.toLocaleString()}</Row> : null}
      </SummaryList>
    </>
  );
}
