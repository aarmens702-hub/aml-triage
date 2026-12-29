import { roundsText, type Bundle } from "../bundle";
import { REC_LABEL, money, pretty, score, shortAcct } from "../format";

// From outputs/headroom_report.md (frozen plan docs/archive/analysis-plan.md; 100 true and 100
// false detector alerts): how well each score separates the detector's false alarms from true alerts.
const HEADROOM = { agent: 0.48, reranker: 0.95 };

interface Props {
  bundle: Bundle;
  onSelectTx: (txId: number) => void;
  onSelectAccount: (id: string) => void;
}

export function CaseBoard({ bundle, onSelectTx, onSelectAccount }: Props) {
  const c = bundle.case;
  const a = c.alert;
  const t = c.triage;
  const typ = c.typology;
  const rec = c.recommendation;

  return (
    <section className="panel board" aria-labelledby="board-h">
      <div className="panel-head">
        <h2 id="board-h">Case board</h2>
        <span className="mono muted">{c.case_id}</span>
      </div>

      <div className="alert-line">
        <span className="eyebrow">Alert</span>
        <div>
          {a.tx_id != null ? (
            <button className="linkish mono" onClick={() => onSelectTx(a.tx_id as number)}>
              tx {a.tx_id}
            </button>
          ) : (
            <span className="muted">no alert tx</span>
          )}{" "}
          · {a.payment_format ?? "?"} · <strong>{money(a.amount, a.currency)}</strong>
          {a.timestamp ? <> · {a.timestamp}</> : null}
        </div>
        <div className="flow mono">
          <button className="linkish" title={a.from_account ?? ""}
            onClick={() => a.from_account && onSelectAccount(a.from_account)}>
            {shortAcct(a.from_account)}
          </button>
          <span aria-hidden>→</span>
          <button className="linkish" title={a.to_account ?? ""}
            onClick={() => a.to_account && onSelectAccount(a.to_account)}>
            {shortAcct(a.to_account)}
          </button>
        </div>
        <div className="muted small">{c.accounts.length} accounts in the case set</div>
      </div>

      <div className="subhead">
        <h3>ML triages, agents investigate</h3>
      </div>
      <div className="tiles">
        <div className="tile">
          <div className="tile-label">Detector</div>
          <div className="tile-value">{score(t.detector_score)}</div>
          <div className="tile-sub">{t.detector_model ?? ""}</div>
        </div>
        <div className="tile">
          <div className="tile-label">Re-ranker</div>
          <div className="tile-value">{score(t.reranker_score)}</div>
          <div className="tile-sub">{t.reranker_model ?? ""}</div>
        </div>
        <div className="tile">
          <div className="tile-label">Re-ranker percentile</div>
          <div className="tile-value">{t.percentile == null ? "–" : t.percentile.toFixed(1)}</div>
          <div className="tile-sub">
            {t.rank != null && t.of != null
              ? `rank ${t.rank.toLocaleString()} of ${t.of.toLocaleString()}`
              : "of alerts"}
          </div>
        </div>
      </div>
      <p className="headroom small muted">
        Headroom test (100 true, 100 false detector alerts): at telling false alarms from true
        alerts, agent AUROC {HEADROOM.agent.toFixed(2)} vs re-ranker {HEADROOM.reranker.toFixed(2)}.
        So ML triages, and agents investigate.
      </p>

      <div className="subhead"><h3>Agents' draft</h3></div>
      <div className="rec-row">
        <span className={`rec rec-${rec === "escalate_for_review" ? "esc" : "low"}`}>
          {REC_LABEL[rec]}
        </span>
        <span className="muted small">Agents draft. A person decides.</span>
      </div>
      <dl className="kv">
        <dt>Typology</dt>
        <dd>
          <strong>{typ.name ? pretty(typ.name) : "not named"}</strong>
          {typ.confidence != null ? <span className="muted"> · {Math.round(typ.confidence * 100)}%</span> : null}
          {typ.named_by ? <span className="muted"> · {pretty(typ.named_by)}</span> : null}
          {Object.keys(typ.views).length ? (
            <div className="muted small">
              {Object.entries(typ.views).map(([who, name], i) => (
                <span key={who}>{i ? " · " : ""}{pretty(who)}: <span className={name === typ.name ? "" : "warn"}>{pretty(name)}</span></span>
              ))}
            </div>
          ) : null}
        </dd>
        <dt>Verifier</dt>
        <dd>
          {typ.verifier_agrees == null ? (
            <span className="muted">no blind re-check</span>
          ) : typ.verifier_agrees ? (
            <span className="ok">✓ agrees ({pretty(typ.verifier_name)})</span>
          ) : (
            <span className="bad">✗ disagrees: {pretty(typ.verifier_name) || "other"}</span>
          )}
        </dd>
        <dt>Citations</dt>
        <dd>
          <span className="ok">{bundle.report.verifier.n_pass} pass</span>
          {" · "}
          <span className={bundle.report.verifier.n_fail ? "bad" : "muted"}>
            {bundle.report.verifier.n_fail} fail
          </span>
          {bundle.report.verifier.n_unchecked ? (
            <span className="muted"> · {bundle.report.verifier.n_unchecked} unchecked</span>
          ) : null}
        </dd>
      </dl>

      <div className="subhead">
        <h3>Open issues</h3>
        <span className="count">{c.open_issues.length}</span>
      </div>
      {c.open_issues.length === 0 ? (
        <p className="muted small">None.</p>
      ) : (
        <ul className="issues">
          {c.open_issues.map((i) => (
            <li key={i.id} className={`issue sev-${i.severity}`}>
              <span className="sev">{i.severity}</span>
              <div>
                <div>{i.text}</div>
                <div className="muted small">
                  {i.id}
                  {i.raised_by ? ` · ${pretty(i.raised_by)}` : ""}
                  {i.rounds?.length ? ` · ${roundsText(i.rounds)}` : ""}
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
