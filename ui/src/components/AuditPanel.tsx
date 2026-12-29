import { useState } from "react";
import type { Audit } from "../bundle";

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
    <section className="section">
      <div className="section-h"><h2>Audit log</h2></div>
      {live ? (
        <p className="muted" style={{ margin: 0 }}>Checked when the investigation finishes.</p>
      ) : (
        <dl className="kv">
          <dt>Hash chain</dt>
          <dd>
            {audit.verified ? "Verified"
              : <span className="bad">{audit.present ? "Not verified" : "No audit log"}</span>}
            {!audit.verified && audit.reason ? (
              <div className="bad small">{audit.first_bad_seq != null ? `Record ${audit.first_bad_seq}: ` : ""}{audit.reason}</div>
            ) : null}
          </dd>
          <dt>Records</dt>
          <dd>{audit.n_events}</dd>
          <dt>Denied calls</dt>
          <dd className={audit.n_deny ? "bad" : ""}>{audit.n_deny}</dd>
          <dt>Anchored head</dt>
          <dd>
            {audit.expected_head == null ? <span className="muted">None stored</span>
              : headMatches ? "Matches" : <span className="bad">Differs</span>}
          </dd>
          <dt>Head</dt>
          <dd>
            {audit.head_hash ? (
              <button className="linkish mono" style={{ fontSize: 12 }} onClick={copy} title={`${audit.head_hash}\nClick to copy`}>
                {copied ? "Copied" : `${audit.head_hash.slice(0, 12)}…`}
              </button>
            ) : <span className="muted">–</span>}
          </dd>
        </dl>
      )}
    </section>
  );
}
