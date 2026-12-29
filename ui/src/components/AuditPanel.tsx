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
    <section className="panel audit" aria-labelledby="audit-h">
      <div className="panel-head">
        <h2 id="audit-h">Audit log</h2>
        <span className="muted small">hash-chained, one record per tool call</span>
      </div>
      {live ? (
        <div className="audit-status is-pending" role="status">
          <span className="big" aria-hidden>…</span>
          <div>
            <strong>Run in progress</strong>
            <div className="small muted">
              {audit.n_allow} allowed · {audit.n_deny} denied so far. The hash chain and its
              anchored head are checked when the case file is ready.
            </div>
          </div>
        </div>
      ) : null}
      {live ? null : <>
      <div className={`audit-status ${audit.verified ? "is-ok" : "is-bad"}`} role="status">
        <span className="big" aria-hidden>{audit.verified ? "✓" : "✗"}</span>
        <div>
          <strong>
            {audit.verified ? "Chain verified" : audit.present ? "Chain NOT verified" : "No audit log"}
          </strong>
          {!audit.verified && audit.reason ? (
            <div className="small">
              {audit.first_bad_seq != null ? `at record ${audit.first_bad_seq}: ` : ""}
              {audit.reason}
            </div>
          ) : null}
        </div>
      </div>
      <dl className="kv">
        <dt>Events</dt>
        <dd>
          {audit.n_events}{" "}
          <span className="muted">
            ({audit.n_allow} allowed · <span className={audit.n_deny ? "bad" : ""}>{audit.n_deny} denied</span>)
          </span>
        </dd>
        <dt>Head</dt>
        <dd>
          {audit.head_hash ? (
            <span className="hash">
              <code title={audit.head_hash}>
                #{audit.head_seq} {audit.head_hash.slice(0, 12)}…{audit.head_hash.slice(-6)}
              </code>
              <button className="btn ghost small" onClick={copy}>{copied ? "copied" : "copy"}</button>
            </span>
          ) : (
            <span className="muted">–</span>
          )}
        </dd>
        <dt>Stored head</dt>
        <dd>
          {audit.expected_head == null ? (
            <span className="muted">none given (truncation not checked)</span>
          ) : headMatches ? (
            <span className="ok">
              ✓ matches
              {anchoredMidChain ? (
                <span className="muted">
                  {" "}(anchored at #{audit.anchor_seq}; {audit.n_after_anchor} later workflow record
                  {audit.n_after_anchor === 1 ? "" : "s"} not covered by the anchor)
                </span>
              ) : null}
            </span>
          ) : (
            <span className="bad">✗ differs</span>
          )}
        </dd>
      </dl>
      </>}
    </section>
  );
}
