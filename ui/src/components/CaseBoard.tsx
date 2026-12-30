import type { ReactNode } from "react";
import type { Bundle } from "../bundle";
import { DECISION_LABEL, amountText, longDate, pretty, score } from "../format";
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

const cap = (t: string) => t.charAt(0).toUpperCase() + t.slice(1);

/** Where the case came from: for the Investigation log tab, not the analyst's first screen. */
export function CaseDetails({ bundle, source }: { bundle: Bundle; source?: string }) {
  const c = bundle.case;
  const run = c.run;
  return (
    <>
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
