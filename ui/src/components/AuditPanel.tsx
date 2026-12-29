import { useState } from "react";
import type { Audit } from "../bundle";
import { Row, SummaryList } from "./gov";

export function AuditPanel({ audit, live = false }: { audit: Audit; live?: boolean }) {
  const [copied, setCopied] = useState(false);
  // An anchored head mid-chain is checked by the exporter at its seq (verified = it matched).
  const anchoredMidChain = audit.anchor_seq != null && audit.verified && audit.n_after_anchor > 0;
  const headMatches =
    audit.expected_head != null && (audit.expected_head === audit.head_hash || anchoredMidChain);
  const copy = async () => {
    if (!audit.head_hash) return;
    try {
      await navigator.clipboard.writeText(audit.head_hash);
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    } catch {
      /* clipboard blocked: the hash is still selectable */
    }
  };

  return (
    <>
      <h2 className="govuk-heading-m">Audit log</h2>
      {live ? (
        <p className="govuk-body app-secondary">Checked when the investigation finishes.</p>
      ) : (
        <SummaryList compact>
          <Row k="Hash chain">
            {audit.verified ? "Verified"
              : <strong className="app-error">{audit.present ? "Not verified" : "No audit log"}</strong>}
            {!audit.verified && audit.reason ? (
              <div className="app-error">{audit.first_bad_seq != null ? `Record ${audit.first_bad_seq}: ` : ""}{audit.reason}</div>
            ) : null}
          </Row>
          <Row k="Records">{audit.n_events}</Row>
          <Row k="Denied calls">{audit.n_deny ? <strong className="app-error">{audit.n_deny}</strong> : audit.n_deny}</Row>
          <Row k="Anchored head">
            {audit.expected_head == null ? <span className="app-secondary">None stored</span>
              : headMatches ? "Matches" : <strong className="app-error">Differs</strong>}
          </Row>
          <Row k="Head">
            {audit.head_hash ? (
              <button type="button" className="app-link-button" onClick={copy} title={`${audit.head_hash}\nSelect to copy`}>
                {copied ? "Copied" : `${audit.head_hash.slice(0, 12)}…`}
              </button>
            ) : <span className="app-secondary">–</span>}
          </Row>
        </SummaryList>
      )}
    </>
  );
}
