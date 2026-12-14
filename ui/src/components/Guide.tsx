/** "How to read this": a short strip above the panels, in the order the replay unfolds. */
export function Guide({ onClose }: { onClose: () => void }) {
  return (
    <section className="guide" aria-labelledby="guide-h">
      <div className="guide-head">
        <h2 id="guide-h">How to read this</h2>
        <button className="btn ghost small" onClick={onClose} aria-label="Hide the guide">Hide</button>
      </div>
      <ol className="guide-steps">
        <li>
          <strong>ML triages.</strong> A detector and a re-ranker score the alert. The agents do not
          rank alerts.
        </li>
        <li>
          <strong>Agents investigate.</strong> Press <kbd>▶ Play</kbd>. The case lead delegates to
          specialists, each with its own signed, narrowed token. Every tool call passes a policy
          gateway, and denials show in red.
        </li>
        <li>
          <strong>The money flow grows.</strong> Accounts and payments appear as agents retrieve them:
          <span className="k k-alert"> orange</span> is the alert, <span className="k k-cite">blue</span>{" "}
          is cited in the report, and grey is retrieved but not cited.
        </li>
        <li>
          <strong>A person decides.</strong> The draft's citations are re-checked against the records
          (✓ or ✗), and the audit chain is verified. The agents never clear or close an alert.
        </li>
      </ol>
    </section>
  );
}
