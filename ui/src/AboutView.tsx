import type { ReactNode } from "react";
import { Row, SummaryList, Tag, type TagColour } from "./components/gov";

/** The landing page: what Mailo is and how it is built, for developers and reviewers.
 *  Every number comes from README.md, docs/health-check.md (holdout run, 2026-12-29) or
 *  docs/case-and-tools.md (the alert count). Update it when they change. */

type Actor = "ML" | "Person" | "Agents" | "Code";
const ACTOR_TAG: Record<Actor, TagColour> = { ML: "turquoise", Person: "blue", Agents: "purple", Code: "grey" };

function Step({ actor, title, children }: { actor: Actor; title: string; children: ReactNode }) {
  return (
    <li className="app-step">
      <p className="govuk-body govuk-!-margin-bottom-1">
        <Tag colour={ACTOR_TAG[actor]}>{actor}</Tag> <strong>{title}</strong>
      </p>
      <div className="govuk-body-s govuk-!-margin-bottom-0">{children}</div>
    </li>
  );
}

const ROLES: { role: string; job: string; limit: string }[] = [
  { role: "Case lead", job: "Plans the investigation, hands tasks to the others and proposes the recommendation.", limit: "Sees only the others' structured results, never their free text." },
  { role: "Transaction analyst", job: "Fetches the payments, accounts and money flows around the alert.", limit: "Only accounts in the case, and only payments up to the alert's time." },
  { role: "Pattern specialist", job: "Names the laundering pattern (fan-out, cycle, scatter-gather and so on).", limit: "Cannot fetch payments itself; works from what the transaction analyst retrieved." },
  { role: "Report writer", job: "Writes the draft, citing a payment for every fact.", limit: "Cannot read raw payments; works from what the others retrieved." },
  { role: "Verifier", job: "Re-checks the payments and names the pattern on its own.", limit: "Never sees the draft's narrative or the others' notes, and writes nothing." },
];

const PROPERTIES: { what: string; how: string; checked: string }[] = [
  { what: "Agents only draft", how: "No agent may close an alert, file a report, send an email or contact a customer, in any context.", checked: "Proved (Lean, Cedar SymCC)" },
  { what: "Least privilege", how: "Each role gets exactly its own tools.", checked: "Proved (Lean)" },
  { what: "Case scope", how: "Every account a call names must be in the case. Others answer as if they did not exist.", checked: "Proved (Lean), tested" },
  { what: "Untrusted text", how: "After reading a payment memo or outside data, an agent loses outside tools and cannot recommend low priority for review.", checked: "Proved (Lean), tested" },
  { what: "Low priority needs nothing open", how: "A policy decision over facts written by code: duties checked, nothing open, not in the top 10% of model risk.", checked: "Proved (Lean), tested" },
  { what: "Reporting rules", how: "12 theorems about the FINTRAC rules the duty check runs, including the $10,000 boundary and deadlines.", checked: "Proved (Lean), tested against Python" },
  { what: "Tamper-evident audit", how: "Every call is hash-chained. If the audit write fails, the result is withheld.", checked: "Tested" },
];

export function AboutView({ workspace }: { workspace: boolean }) {
  return (
    <div className="govuk-grid-row">
      <div className="govuk-grid-column-two-thirds">
        <h1 className="govuk-heading-xl">How Mailo works</h1>
        <p className="govuk-body-l">
          Mailo helps an anti-money-laundering analyst with a flagged payment. A team of AI agents
          investigates it and drafts a case file. Code checks every fact. The analyst makes the call.
        </p>
        <p className="govuk-body">The agents cannot close an alert, file a report or contact anyone.</p>
        <div className="govuk-inset-text">
          All data is synthetic (IBM AMLworld). The FINTRAC rules are a model. Nothing here is compliance advice.
        </div>
        <p className="govuk-body">
          <a className="govuk-link" href="#/replay">See a recorded case</a>
          {workspace ? <> or <a className="govuk-link" href="#/queue">open the alert queue</a></> : null}.
        </p>

        <h2 className="govuk-heading-l govuk-!-margin-top-8">From payment to decision</h2>
        <ol className="app-steps" aria-label="From payment to decision">
          <Step actor="ML" title="Rank the alerts">
            An XGBoost model scores the payments. 30,303 are flagged and ranked by risk.
          </Step>
          <Step actor="Person" title="Open an alert">
            The analyst picks an alert from the queue and starts an investigation.
          </Step>
          <Step actor="Agents" title="Investigate">
            Five agents fetch the payments, name the pattern, draft a case file that cites a
            payment for every fact, and propose one of two queue positions: escalate for review or
            low priority for review. About 3 minutes per alert.
          </Step>
          <Step actor="Code" title="Check">
            Every citation is compared with the ledger, field by field. The reporting duties are
            worked out by rules proved in Lean. If anything is open, code turns the proposal into
            escalate for review. Either way a person looks at the case.
          </Step>
          <Step actor="Person" title="Decide">
            The analyst escalates the case or records no further action. Each decision goes into a
            hash-chained log.
          </Step>
        </ol>

        <h2 className="govuk-heading-l govuk-!-margin-top-8">The five agents</h2>
        <p className="govuk-body">All five run on Claude Haiku. Running the report writer and verifier on Claude Sonnet instead was no better on any measure and cost 6.6 times as much.</p>
        <div className="app-table-wrap">
          <table className="govuk-table">
            <thead className="govuk-table__head">
              <tr className="govuk-table__row">
                <th scope="col" className="govuk-table__header">Agent</th>
                <th scope="col" className="govuk-table__header">Job</th>
                <th scope="col" className="govuk-table__header">Limit</th>
              </tr>
            </thead>
            <tbody className="govuk-table__body">
              {ROLES.map((r) => (
                <tr key={r.role} className="govuk-table__row">
                  <th scope="row" className="govuk-table__header app-nowrap">{r.role}</th>
                  <td className="govuk-table__cell">{r.job}</td>
                  <td className="govuk-table__cell">{r.limit}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <h2 className="govuk-heading-l govuk-!-margin-top-8">Every tool call goes through a gateway</h2>
        <p className="govuk-body">
          Each agent can reach only its own gateway. The gateway holds the agent's token, so the
          model never sees it.
        </p>
        <ol className="app-steps" aria-label="One tool call">
          <Step actor="Agents" title="Ask for a tool">For example, list the payments of an account.</Step>
          <li className="app-steps__group">
            <p className="app-steps__group-title">Gateway, one per agent</p>
            <ol className="app-steps">
              <Step actor="Code" title="1. Check the token">Signed, not expired, and it names this tool and these accounts. Tokens can only narrow as they pass from agent to agent.</Step>
              <Step actor="Code" title="2. Ask the policy">Cedar denies by default. It checks the role, the case's accounts and whether the agent has read untrusted text.</Step>
              <Step actor="Code" title="3. Run the tool">On payments up to the alert's time, with no labels or raw account numbers. A call that writes is logged before it runs.</Step>
              <Step actor="Code" title="4. Filter the result">Accounts outside the case are removed.</Step>
              <Step actor="Code" title="5. Write the audit record">Hash-chained to the one before, with a digest of what the agent will see. If the write fails, nothing is returned.</Step>
              <Step actor="Code" title="6. Mark untrusted text">If the result carries untrusted text, such as a payment memo, the agent is marked as having read it before it sees the result.</Step>
            </ol>
          </li>
          <Step actor="Agents" title="Get the result, or a denial">A denial says which rule refused it, and is in the audit log too.</Step>
        </ol>

        <h2 className="govuk-heading-l govuk-!-margin-top-8">What only a person can do</h2>
        <ul className="govuk-list govuk-list--bullet">
          <li>Make the final call on a case</li>
          <li>File a report with FINTRAC</li>
          <li>Close an alert or contact a customer</li>
          <li>Turn a note into knowledge every case can use</li>
        </ul>

        <h2 className="govuk-heading-l govuk-!-margin-top-8">Proved, tested, and not guaranteed</h2>
        <p className="govuk-body">"Proved" means a Lean proof or a Cedar SymCC analysis. "Tested" means automated tests (1,719 of them).</p>
        <div className="app-table-wrap">
          <table className="govuk-table">
            <thead className="govuk-table__head">
              <tr className="govuk-table__row">
                <th scope="col" className="govuk-table__header">Property</th>
                <th scope="col" className="govuk-table__header">What holds</th>
                <th scope="col" className="govuk-table__header">Checked by</th>
              </tr>
            </thead>
            <tbody className="govuk-table__body">
              {PROPERTIES.map((p) => (
                <tr key={p.what} className="govuk-table__row">
                  <th scope="row" className="govuk-table__header">{p.what}</th>
                  <td className="govuk-table__cell">{p.how}</td>
                  <td className="govuk-table__cell">{p.checked}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <h3 className="govuk-heading-m">Not guaranteed</h3>
        <ul className="govuk-list govuk-list--bullet">
          <li><strong>Correct drafts.</strong> The gateway controls what agents can do, not what they write. A planted payment memo could still steer a draft.</li>
          <li><strong>The code around the proofs.</strong> The proofs cover the policy's decisions. The Python that feeds them is tested, not proved.</li>
          <li><strong>Every reporting duty.</strong> The data has no countries, so some reports cannot be checked. Suspicious transaction reports need judgement and are not modelled.</li>
          <li><strong>Real-world results.</strong> The data, memos and screening vendor are all synthetic.</li>
        </ul>

        <h2 className="govuk-heading-l govuk-!-margin-top-8">How well it works</h2>
        <p className="govuk-body">
          Health check on 24 alerts never used for tuning (16 laundering, 8 non-laundering), graded
          by code against the dataset's known answers.
        </p>
        <SummaryList>
          <Row k="Laundering alerts escalated"><strong>16 of 16</strong></Row>
          <Row k="Non-laundering alerts sent to low priority">1 of 8</Row>
          <Row k="Pattern named correctly">1 of 16</Row>
          <Row k="Drafts with every citation correct">81% (laundering), 88% (non-laundering)</Row>
          <Row k="Time and cost per alert">About 3 minutes, about USD 0.05 at list price</Row>
        </SummaryList>
        <p className="govuk-body">
          So it is safe but cautious: it has not missed a laundering case, but it escalates most
          non-laundering ones too, and naming the pattern is its weakest part.
        </p>

        <h2 className="govuk-heading-l govuk-!-margin-top-8">What did not work</h2>
        <p className="govuk-body">
          The first question was whether agents can tell false alarms from real laundering. A
          pre-registered test on 200 alerts said no: the agent scored 0.48 AUROC, no better than
          chance, against 0.95 for a simple XGBoost ranker. So ranking stays with the model, and the
          agents do what a ranker cannot: gather the evidence, name the pattern, check the duties
          and draft a case a person can verify.
        </p>

        <h2 className="govuk-heading-l govuk-!-margin-top-8">Built with</h2>
        <SummaryList>
          <Row k="Agents">Claude Agent SDK, Claude Haiku</Row>
          <Row k="Tools">Model Context Protocol servers behind a gateway per agent</Row>
          <Row k="Policy">Cedar, analysed with SymCC in CI</Row>
          <Row k="Identity">Biscuit capability tokens</Row>
          <Row k="Rules and proofs">Lean 4</Row>
          <Row k="Workflow">LangGraph, with checkpoints so a crashed run resumes</Row>
          <Row k="Ranking">XGBoost, SHAP for the reasons</Row>
          <Row k="Interface">React, GOV.UK Frontend, MOJ Frontend</Row>
          <Row k="Data">IBM AMLworld HI-Small (synthetic)</Row>
        </SummaryList>
      </div>
    </div>
  );
}
