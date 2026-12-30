import { useRef, type MouseEvent } from "react";
import type { Bundle } from "../bundle";
import { REC_LABEL } from "../format";
import { useNameOf } from "../names";
import { buildOverview, type Line } from "../overview";

/** Renders the overview built in overview.ts (tested in overview.test.ts). While a run is
 *  still going (`pending`) it shows only the money seen so far. */

function Text({ line }: { line: Line }) {
  return <>{line.map((s, i) => (typeof s === "string" ? <span key={i}>{s}</span> : <strong key={i}>{s.b}</strong>))}</>;
}

export function CaseOverview({ bundle, pending = false }: { bundle: Bundle; pending?: boolean }) {
  const nameOf = useNameOf();
  const ov = buildOverview(bundle, nameOf, { pending });
  const judgementRef = useRef<HTMLHeadingElement>(null);
  const jump = (e: MouseEvent) => {
    e.preventDefault();
    judgementRef.current?.scrollIntoView({ behavior: "smooth" });
    judgementRef.current?.focus({ preventScroll: true });
  };
  const n = ov.judgement.length;
  return (
    <>
      {pending ? (
        <p className="govuk-body-l govuk-!-margin-bottom-4">
          The agents are still working. Their findings appear in the case file when the investigation finishes.
        </p>
      ) : (
        <p className="govuk-body-l govuk-!-margin-bottom-4">
          Agents recommend: <strong>{REC_LABEL[ov.recommendation]}</strong>
          {n ? <>
            <span className="app-secondary"> · </span>
            <a className="govuk-link" href="#needs-judgement" onClick={jump}>{n} thing{n === 1 ? "" : "s"} need{n === 1 ? "s" : ""} your judgement</a>
          </> : null}
        </p>
      )}

      <figure className="app-flow">
        <figcaption className="govuk-visually-hidden">How the money moved{pending ? " so far" : ""}</figcaption>
        <ol className="app-flow__rows">
          {ov.flows.map((f, i) => (
            <li key={i} className={`app-flow__row${f.isAlert ? " app-flow__row--alert" : ""}`}>
              <span className="app-flow__acct" title={f.from}>{nameOf(f.from)}<span className="govuk-visually-hidden"> paid</span></span>
              <span className="app-flow__arrow"><span className="app-flow__label">{f.label}</span></span>
              <span className="app-flow__acct" title={f.to}><span className="govuk-visually-hidden">to </span>{nameOf(f.to)}</span>
            </li>
          ))}
        </ol>
        {ov.moreAccounts > 0 ? <p className="govuk-body-s app-secondary">{ov.moreAccounts} more accounts are in the full money flow below.</p> : null}
      </figure>

      {pending ? null : (
        <>
          {ov.standouts.length ? (
            <>
              <h2 className="govuk-heading-m">What stands out</h2>
              <ul className="govuk-list govuk-list--bullet">{ov.standouts.map((l, i) => <li key={i}><Text line={l} /></li>)}</ul>
            </>
          ) : null}

          <h2 className="govuk-heading-m" id="needs-judgement" ref={judgementRef} tabIndex={-1}>Needs your judgement</h2>
          {n ? (
            <ul className="govuk-list govuk-list--bullet">
              {ov.judgement.map((j, i) => (
                <li key={i}>
                  <Text line={j.line} />
                  {j.fold ? (
                    <details className="govuk-details govuk-!-margin-top-1 govuk-!-margin-bottom-0">
                      <summary className="govuk-details__summary"><span className="govuk-details__summary-text">{j.fold.title}</span></summary>
                      <div className="govuk-details__text">
                        <ul className="govuk-list govuk-list--bullet">{j.fold.items.map((t, k) => <li key={k}>{t}</li>)}</ul>
                      </div>
                    </details>
                  ) : null}
                </li>
              ))}
            </ul>
          ) : <p className="govuk-body">Nothing. The checks and the blind re-check found no open question.</p>}

          {ov.owed ? (
            <>
              <h2 className="govuk-heading-m">Reports owed</h2>
              {ov.owed.status === "not_run" ? <p className="govuk-body">Not checked: the reporting-duty check did not run for this case file.</p>
                : ov.owed.lines.length || ov.owed.more ? (
                  <ul className="govuk-list govuk-list--bullet">
                    {ov.owed.lines.map((l, i) => <li key={i}><Text line={l} /></li>)}
                    {ov.owed.more ? <li>{ov.owed.more} {ov.owed.lines.length ? "more " : ""}owed by the sender or receiver, listed under every reporting duty below</li> : null}
                  </ul>
                ) : <p className="govuk-body">None for the sender or receiver.</p>}
              {ov.owed.other ? <p className="govuk-body-s app-secondary">Other accounts in the case have {ov.owed.other.toLocaleString("en-US")} reporting duties. They do not affect this decision.</p> : null}
            </>
          ) : null}
        </>
      )}
    </>
  );
}
