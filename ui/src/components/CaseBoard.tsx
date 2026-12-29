import type { ReactNode } from "react";
import { roundsText, type Bundle } from "../bundle";
import { DECISION_LABEL, REC_LABEL, ccy, longDate, pretty, score, shortAcct, topShare } from "../format";

const amountText = (v: number | null) =>
  v == null ? "–" : v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

/** The page title: the alert's amount and the case's status, the analyst's actions on the
 *  right, then a row of the facts an analyst reads first. */
export function CaseHeader({ bundle, crumbs, actions, decided, onSelectTx, onSelectAccount }: {
  bundle: Bundle;
  crumbs?: ReactNode;
  actions?: ReactNode;
  /** the analyst's decision, if made */
  decided?: string | null;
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
    <button className="linkish mono" title={id ?? ""} onClick={() => id && onSelectAccount(id)}>{shortAcct(id)}</button>
  );

  return (
    <header className="case-header">
      {crumbs ? <div className="crumbs">{crumbs}</div> : null}
      <div className="title-row">
        <h1 className="page-title">
          {amountText(a.amount)} <span className="faint" style={{ fontWeight: 400 }}>{ccy(a.currency)}</span>
        </h1>
        <span className={`badge ${decided === "escalate" ? "warn" : decided ? "" : "info"}`}>
          {decided ? DECISION_LABEL[decided] : "Awaiting decision"}
        </span>
        {actions ? <div className="push">{actions}</div> : null}
      </div>
      <div className="title-sub">
        {a.payment_format ?? "Payment"} on {longDate(a.timestamp)}, alert{" "}
        {a.tx_id != null ? <button className="linkish" onClick={() => onSelectTx(a.tx_id as number)}>{a.tx_id}</button> : "–"}
      </div>
      <div className="facts">
        <div className="fact"><div className="k">From</div><div className="v">{acct(a.from_account)}</div></div>
        <div className="fact"><div className="k">To</div><div className="v">{acct(a.to_account)}</div></div>
        <div className="fact">
          <div className="k">Agents recommend</div>
          <div className={`v ${c.recommendation === "escalate_for_review" ? "warn" : ""}`}>{REC_LABEL[c.recommendation]}</div>
        </div>
        <div className="fact">
          <div className="k">Typology</div>
          <div className="v">
            {typ.name ? pretty(typ.name) : <span className="muted">Not named</span>}
            {typ.verifier_agrees === false ? <span className="warn"> (disputed)</span> : null}
          </div>
        </div>
        <div className="fact">
          <div className="k">Model risk</div>
          <div className="v">{topShare(c.triage.percentile)}</div>
        </div>
        <div className="fact">
          <div className="k">Citations</div>
          <div className="v">
            {nCites === 0 ? <span className="muted">None</span>
              : v.n_fail ? <span className="bad">{v.n_fail} of {nCites} wrong</span>
              : `All ${nCites} correct`}
          </div>
        </div>
        <div className="fact">
          <div className="k">Reporting duties</div>
          <div className={`v ${o?.open_duties ? "warn" : ""}`}>
            {!o ? <span className="muted">Not checked</span>
              : o.open_duties ? `${o.open_duties} open` : o.needs_human_count ? `${o.needs_human_count} to review` : "None"}
          </div>
        </div>
      </div>
    </header>
  );
}

const SEV_CLASS: Record<string, string> = { high: "bad", medium: "warn", low: "muted" };

/** The Summary tab's right column: open issues, then where the case came from. */
export function CaseSide({ bundle, source }: { bundle: Bundle; source?: string }) {
  const c = bundle.case;
  const run = c.run;
  return (
    <>
      <section className="section">
        <div className="section-h"><h2>Open issues</h2>{c.open_issues.length ? <span className="muted">{c.open_issues.length}</span> : null}</div>
        {c.open_issues.length === 0 ? <p className="muted" style={{ margin: 0 }}>None.</p> : (
          <ul className="issues">
            {c.open_issues.map((i) => (
              <li key={i.id} className="issue">
                <div style={{ color: "var(--fg)" }}>
                  <span className={SEV_CLASS[i.severity] ?? ""} style={{ fontWeight: 600 }}>
                    {i.severity[0]?.toUpperCase()}{i.severity.slice(1)}:
                  </span>{" "}
                  {i.text}
                </div>
                <div className="faint small">Raised by {i.raised_by ? pretty(i.raised_by) : "the checks"}{i.rounds?.length ? `, ${roundsText(i.rounds)}` : ""}</div>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section className="section">
        <div className="section-h"><h2>Details</h2></div>
        <dl className="kv">
          <dt>Case</dt><dd className="mono" style={{ fontSize: 12 }}>{c.case_id}</dd>
          {source ? <><dt>Source</dt><dd>{source}</dd></> : null}
          <dt>Accounts</dt><dd>{c.accounts.length} in the case set</dd>
          {run.wall_s ? <><dt>Investigation</dt><dd>{Math.round(run.wall_s / 60)} min{run.model ? `, ${run.model}` : ""}</dd></> : null}
        </dl>
      </section>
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
    <section className="section">
      <div className="section-h"><h2>Typology and scores</h2></div>
      <dl className="kv">
        {views.map(([who, name]) => (
          <span key={who} style={{ display: "contents" }}>
            <dt>{pretty(who)}</dt>
            <dd className={name === typ.name ? "" : "warn"}>{pretty(name)}</dd>
          </span>
        ))}
        <dt>Blind re-check</dt>
        <dd className={typ.verifier_agrees === false ? "warn" : ""}>
          {typ.verifier_agrees == null ? "Not run" : typ.verifier_agrees ? "Agrees" : `Disagrees: ${pretty(typ.verifier_name) || "other"}`}
        </dd>
        {typ.confidence != null ? <><dt>Confidence</dt><dd>{Math.round(typ.confidence * 100)}%</dd></> : null}
        <dt>Re-ranker</dt><dd>{score(t.reranker_score)}, percentile {t.percentile == null ? "–" : t.percentile.toFixed(1)}</dd>
        <dt>Detector</dt><dd>{score(t.detector_score)}</dd>
        {t.rank != null && t.of != null ? <><dt>Rank</dt><dd>{t.rank.toLocaleString()} of {t.of.toLocaleString()}</dd></> : null}
      </dl>
    </section>
  );
}
